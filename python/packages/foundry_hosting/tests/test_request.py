# Copyright (c) Microsoft. All rights reserved.

"""Responses and Invocations request models and option policies."""

from __future__ import annotations

from typing import Any, assert_type, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from agent_framework import ChatOptions
from agent_framework.openai import OpenAIChatOptions
from azure.ai.agentserver.responses import ResponseContext
from azure.ai.agentserver.responses.models import CreateResponse

from agent_framework_foundry_hosting import ParsedHostedAgentRequest, ResponsesRequest
from agent_framework_foundry_hosting._scope import FoundryRequestScope
from agent_framework_foundry_hosting._shared import (
    apply_extra_fields_policy,
    parse_agent_turn,
    response_extra_fields,
    validate_extra_fields_policy,
)


def test_response_extra_fields_names_unconsumed_settings_without_inspecting_extra_body() -> None:
    request = cast(
        CreateResponse,
        {
            "input": "hello",
            "model": "test-model",
            "metadata": {"source": "caller"},
            "store": True,
            "stream": False,
            "background": False,
            "conversation": "outer-conversation",
            "previous_response_id": None,
            "agent_session_id": "forged-sandbox",
            "max_output_tokens": 300,
            "temperature": None,
            "reasoning": {"effort": "high"},
            "extra_body": {"max_tokens": 150, "session_id": "forged"},
            "user": "caller",
            "stream_options": {"include_obfuscation": True},
        },
    )

    assert response_extra_fields(request) == ["extra_body", "max_output_tokens", "reasoning", "stream_options", "user"]
    assert response_extra_fields(cast(CreateResponse, {"input": "hi", "model": "m"})) == []


def test_response_request_copies_the_payload() -> None:
    payload = cast(CreateResponse, {"input": "hello", "metadata": {"source": "caller"}})
    context = MagicMock(spec=ResponseContext)
    context.response_id = "outer-id"
    context.conversation_id = None
    scope = FoundryRequestScope(session_id="sandbox", user_id="user", call_id="call", is_hosted=True)
    request = ResponsesRequest(payload, context, scope)

    request.request["metadata"]["source"] = "copied"
    assert payload["metadata"] == {"source": "caller"}
    assert request.scope is scope
    assert request.response_id == "outer-id"
    assert not hasattr(request, "options")


async def test_explicit_message_migration_helper_converts_only_current_turn() -> None:
    context = MagicMock(spec=ResponseContext)
    context.response_id = "outer-id"
    context.conversation_id = None
    items = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "current"}]}]
    approval = {"type": "mcp_approval_response", "approval_request_id": "pending", "approve": True}
    context.get_input_items = AsyncMock(return_value=[*items, approval])
    request = ResponsesRequest(
        cast(CreateResponse, {"input": "current"}),
        context,
        FoundryRequestScope("sandbox", "user", "call", True),
    )
    converted = [MagicMock()]
    with patch(
        "agent_framework_foundry_hosting._responses_shared._items_to_messages",
        new=AsyncMock(return_value=converted),
    ) as converter:
        result = await request.get_input_messages()

    assert result is converted
    converter.assert_awaited_once_with(items)


@pytest.mark.parametrize("mode", ["ignore", "warn", "error"])
def test_supported_extra_field_policies(mode: str) -> None:
    assert validate_extra_fields_policy(mode) == mode


def test_unknown_extra_field_policy_fails_at_construction() -> None:
    with pytest.raises(ValueError, match="extra_fields"):
        validate_extra_fields_policy("silent")


def test_extra_fields_policy_warns_ignores_or_rejects(caplog: pytest.LogCaptureFixture) -> None:
    apply_extra_fields_policy("ignore", ["temperature"], protocol="Responses")
    apply_extra_fields_policy("warn", [], protocol="Responses")
    assert caplog.text == ""
    apply_extra_fields_policy("warn", ["tools", "temperature"], protocol="Responses")
    expected_message = "These Responses request fields are not allowed by the default input parser: temperature, tools."
    assert expected_message in caplog.text
    with pytest.raises(ValueError, match="Supply parse_input"):
        apply_extra_fields_policy("error", ["temperature"], protocol="Invocations")


async def test_parse_agent_turn_accepts_sync_and_async_parsers() -> None:
    async def parse_async(request: str) -> ParsedHostedAgentRequest[OpenAIChatOptions]:
        return ParsedHostedAgentRequest[OpenAIChatOptions](
            messages=request, options={"temperature": 0.5, "reasoning": {"effort": "high"}}
        )

    sync_turn = await parse_agent_turn(
        lambda request: ParsedHostedAgentRequest[OpenAIChatOptions](
            messages=request, options={"temperature": 0.5, "reasoning": {"effort": "high"}}
        ),
        "sync",
    )
    async_turn = await parse_agent_turn(parse_async, "async")
    assert_type(sync_turn, ParsedHostedAgentRequest[OpenAIChatOptions])
    assert_type(async_turn, ParsedHostedAgentRequest[OpenAIChatOptions])
    assert_type(async_turn.options, OpenAIChatOptions)
    assert sync_turn.messages == "sync"
    assert async_turn.messages == "async"
    assert sync_turn.options == async_turn.options == {"temperature": 0.5, "reasoning": {"effort": "high"}}
    with pytest.raises(TypeError, match="parse_input must return ParsedHostedAgentRequest"):
        await parse_agent_turn(lambda _request: cast(Any, "hello"), "invalid")


def test_parsed_hosted_agent_request_accepts_typed_messages() -> None:
    first = ParsedHostedAgentRequest[ChatOptions[None]](messages="hello", options={})
    second = ParsedHostedAgentRequest[ChatOptions[None]](messages="world", options={}, stream=True, background=False)
    assert_type(first, ParsedHostedAgentRequest[ChatOptions[None]])
    assert first.messages == "hello"
    assert first.options == second.options == {}
    assert first.options is not second.options
    assert first.stream is None
    assert first.background is None
    assert second.stream is True
    assert second.background is False


def test_parsed_hosted_agent_request_requires_options() -> None:
    with pytest.raises(TypeError, match="options"):
        cast(Any, ParsedHostedAgentRequest)(messages="hello")


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"messages": None, "options": {}}, "messages"),
        ({"messages": [object()], "options": {}}, "messages"),
        ({"messages": "hello", "options": "not an object"}, "options"),
        ({"messages": "hello", "options": {1: "wrong key"}}, "options"),
        ({"messages": "hello", "options": {}, "stream": "true"}, "stream"),
        ({"messages": "hello", "options": {}, "background": 1}, "background"),
    ],
)
def test_parsed_hosted_agent_request_rejects_invalid_parser_values(kwargs: dict[str, Any], error: str) -> None:
    with pytest.raises(TypeError, match=error):
        ParsedHostedAgentRequest(**cast(Any, kwargs))
