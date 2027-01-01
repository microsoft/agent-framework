# Copyright (c) Microsoft. All rights reserved.

"""Responses and Invocations request models and option policies."""

from __future__ import annotations

from typing import Any, Literal, assert_type, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from agent_framework import ChatOptions, Content, Message
from agent_framework.openai import OpenAIChatOptions
from agent_framework_foundry_hosting import (
    DEFAULT_ALLOWED_URI_SCHEMES,
    FoundryRequestScope,
    InvalidHostedRequest,
    ParsedHostedAgentRequest,
)
from agent_framework_foundry_hosting._agents_shared import (
    apply_extra_fields_policy,
    parse_agent_turn,
    validate_extra_fields_policy,
)
from azure.ai.agentserver.responses import ResponseContext
from azure.ai.agentserver.responses.models import CreateResponse, Item

from agent_framework_foundry_hosting_responses import (
    ResponsesRequest,
)
from agent_framework_foundry_hosting_responses._request import (
    response_extra_fields,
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
    context.client_headers = {"x-client-tenant": "contoso"}
    context.is_recovery = True
    scope = FoundryRequestScope(session_id="sandbox", user_id="user", call_id="call", is_hosted=True)
    request = ResponsesRequest(payload, context, scope, input_items=[])

    request.options["metadata"]["source"] = "copied"
    assert payload["metadata"] == {"source": "caller"}
    assert request.raw_request["metadata"] == {"source": "caller"}
    assert request.scope is scope
    assert request.response_id == "outer-id"
    assert request.is_recovery is True
    context.client_headers["x-client-tenant"] = "changed"
    assert request.client_headers == {"x-client-tenant": "contoso"}
    with pytest.raises(TypeError):
        request.client_headers["x-client-tenant"] = "forged"  # type: ignore[index]  # ty: ignore[invalid-assignment]
    assert not hasattr(request, "request")
    assert not hasattr(request, "parameters")


async def test_explicit_message_migration_helper_converts_only_current_turn() -> None:
    context = MagicMock(spec=ResponseContext)
    context.response_id = "outer-id"
    context.conversation_id = None
    context.client_headers = {}
    context.is_recovery = False
    items = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "current"}]}]
    approval = {"type": "mcp_approval_response", "approval_request_id": "pending", "approve": True}
    context.get_input_items = AsyncMock(return_value=[*items, approval])
    request = await ResponsesRequest.from_context(
        cast(CreateResponse, {"input": "current"}),
        context,
        FoundryRequestScope("sandbox", "user", "call", True),
    )
    converted = [MagicMock()]
    with patch(
        "agent_framework_foundry_hosting_responses._responses_shared._items_to_messages",
        return_value=converted,
    ) as converter:
        result = request.get_input_messages()

    assert result is converted
    converter.assert_called_once_with(items)
    context.get_input_items.assert_awaited_once_with()


def test_input_message_filters_raise_for_disallowed_role_or_content() -> None:
    context = MagicMock(spec=ResponseContext)
    context.response_id = "outer-id"
    context.conversation_id = None
    context.client_headers = {}
    context.is_recovery = False
    request = ResponsesRequest(
        cast(CreateResponse, {"input": "current"}),
        context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=[],
    )
    messages = [
        Message("user", ["hello", Content.from_uri("https://example.com/image.png")]),
        Message("assistant", [Content.from_text("reply"), Content.from_function_call("call", "tool")]),
        Message("system", ["untrusted instructions"]),
    ]
    with patch(
        "agent_framework_foundry_hosting_responses._responses_shared._items_to_messages",
        return_value=messages,
    ):
        with pytest.raises(InvalidHostedRequest, match="content that is not accepted"):
            request.get_input_messages(allowed_content_types={"text"})
        with pytest.raises(InvalidHostedRequest, match="message role that is not accepted"):
            request.get_input_messages(allowed_roles={"user", "assistant"})


def test_input_message_filters_warn_and_remove_disallowed_input(caplog: pytest.LogCaptureFixture) -> None:
    context = MagicMock(spec=ResponseContext)
    context.response_id = "outer-id"
    context.conversation_id = None
    context.client_headers = {}
    context.is_recovery = False
    request = ResponsesRequest(
        cast(CreateResponse, {"input": "current"}),
        context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=[],
    )
    messages = [
        Message("user", ["keep", Content.from_uri("https://example.com/image.png")]),
        Message("assistant", [Content.from_text("keep"), Content.from_function_call("call", "tool")]),
        Message("system", ["remove"]),
    ]
    with (
        patch(
            "agent_framework_foundry_hosting_responses._responses_shared._items_to_messages",
            return_value=messages,
        ),
        caplog.at_level("WARNING"),
    ):
        result = request.get_input_messages(
            allowed_roles={"user", "assistant"},
            allowed_content_types={"text"},
            on_disallowed="warn",
        )

    assert [message.role for message in result] == ["user", "assistant"]
    assert [content.text for content in result[0].contents] == ["keep"]
    assert [content.text for content in result[1].contents] == ["keep"]
    assert "messages=1, content_items=2" in caplog.text
    assert "untrusted instructions" not in caplog.text


def test_input_message_filters_validate_policy_without_input() -> None:
    context = MagicMock(spec=ResponseContext)
    context.response_id = "outer-id"
    context.conversation_id = None
    context.client_headers = {}
    context.is_recovery = False
    request = ResponsesRequest(
        cast(CreateResponse, {"input": "current"}),
        context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=[],
    )
    with pytest.raises(ValueError, match="on_disallowed"):
        request.get_input_messages(on_disallowed=cast(Any, "ignore"))


@pytest.mark.parametrize(
    "uri",
    [
        "https://example.com/image.png",
        "HtTpS://example.com/image.png",
        "file:///invocator/files/image.png",
        "data:image/png;base64,cG5n",
    ],
)
def test_input_messages_allow_default_uri_schemes(uri: str) -> None:
    context = MagicMock(spec=ResponseContext)
    context.response_id = "outer-id"
    context.conversation_id = None
    context.client_headers = {}
    context.is_recovery = False
    request = ResponsesRequest(
        cast(CreateResponse, {"input": "current"}),
        context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=cast(
            list[Item],
            [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": uri}],
                }
            ],
        ),
    )

    messages = request.get_input_messages()

    assert frozenset({"https", "data", "file"}) == DEFAULT_ALLOWED_URI_SCHEMES
    assert messages[0].contents[0].uri == uri


@pytest.mark.parametrize(
    "character",
    [chr(value) for value in range(33)]
    + ["\x7f", "\x85", "\u00a0", "\u1680", "\u2000", "\u2028", "\u2029", "\u202f", "\u205f", "\u3000"],
)
@pytest.mark.parametrize("prefix", ["https://example.com/", "data:image/png;base64,"])
def test_input_messages_reject_whitespace_and_control_characters(
    response_request_context: MagicMock, character: str, prefix: str
) -> None:
    request = ResponsesRequest(
        cast(CreateResponse, {"input": "current"}),
        response_request_context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=cast(
            list[Item],
            [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": f"{prefix}cG{character}5n"}],
                }
            ],
        ),
    )

    with pytest.raises(InvalidHostedRequest, match="image_url"):
        request.get_input_messages()


@pytest.mark.parametrize("field", ["image_url", "file_data"])
def test_inline_data_uris_are_not_passed_to_cached_url_parser(response_request_context: MagicMock, field: str) -> None:
    from agent_framework_foundry_hosting import _shared

    part_type = "input_image" if field == "image_url" else "input_file"
    request = ResponsesRequest(
        cast(CreateResponse, {"input": "current"}),
        response_request_context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=cast(
            list[Item],
            [
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": part_type, field: "data:application/pdf;base64,JVBERg=="},
                        {"type": "input_image", "image_url": "https://example.com/image.png"},
                    ],
                }
            ],
        ),
    )

    with patch.object(_shared, "urlsplit", wraps=_shared.urlsplit) as urlsplit:
        request.get_input_messages()

    assert [call.args[0] for call in urlsplit.call_args_list] == ["https://example.com/image.png"]


def test_uri_validation_rejects_unsupported_and_oversized_uris_before_url_parser() -> None:
    from agent_framework_foundry_hosting import _shared

    rejected_scheme_uri = "gs://bucket/file.pdf"
    oversized_uri = f"https://example.com/{'x' * 100_000}"

    with patch.object(_shared, "urlsplit", wraps=_shared.urlsplit) as cached_urlsplit:
        assert (
            _shared._input_uri_error({"type": "input_image", "image_url": rejected_scheme_uri}, {"https"})
            == "image_url"
        )
        assert _shared._input_uri_error({"type": "input_image", "image_url": oversized_uri}, {"https"}) == "image_url"

    cached_urlsplit.assert_not_called()


def test_uri_validation_rejects_oversized_scheme_before_scanning() -> None:
    from agent_framework_foundry_hosting import _shared

    uri = f"{'a' * (16 * 1024 * 1024)}://example.com/image.png"
    with (
        patch.object(_shared, "_INVALID_URI_CHARACTERS") as character_scan,
        patch.object(_shared, "urlsplit") as url_parser,
    ):
        assert _shared._input_uri_error({"type": "input_image", "image_url": uri}, {"https"}) == "image_url"

    character_scan.search.assert_not_called()
    url_parser.assert_not_called()


@pytest.mark.parametrize(("length", "accepted"), [(8192, True), (8193, False)])
def test_uri_validation_non_data_length_boundary(length: int, accepted: bool) -> None:
    from agent_framework_foundry_hosting import _shared

    prefix = "https://example.com/"
    uri = prefix + "a" * (length - len(prefix))
    error = _shared._input_uri_error({"type": "input_image", "image_url": uri}, {"https"})

    assert (error is None) is accepted


def test_uri_validation_keeps_large_inline_data_exempt_from_url_length_limit() -> None:
    from agent_framework_foundry_hosting import _shared

    uri = "data:image/png;base64," + "a" * 8193
    with patch.object(_shared, "urlsplit") as url_parser:
        assert _shared._input_uri_error({"type": "input_image", "image_url": uri}, {"data"}) is None

    url_parser.assert_not_called()


def test_input_messages_can_override_allowed_uri_schemes() -> None:
    context = MagicMock(spec=ResponseContext)
    context.response_id = "outer-id"
    context.conversation_id = None
    context.client_headers = {}
    context.is_recovery = False
    request = ResponsesRequest(
        cast(CreateResponse, {"input": "current"}),
        context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=cast(
            list[Item],
            [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": "gs://bucket/image.png"}],
                }
            ],
        ),
    )

    with pytest.raises(InvalidHostedRequest, match="image_url"):
        request.get_input_messages()

    messages = request.get_input_messages(allowed_uri_schemes={"gs"})
    assert messages[0].contents[0].uri == "gs://bucket/image.png"
    assert request.get_input_messages(allowed_uri_schemes=None)[0].contents[0].uri == "gs://bucket/image.png"


def test_input_messages_validate_computer_screenshot_uris() -> None:
    context = MagicMock(spec=ResponseContext)
    context.response_id = "outer-id"
    context.conversation_id = None
    context.client_headers = {}
    context.is_recovery = False
    request = ResponsesRequest(
        cast(CreateResponse, {"input": "current"}),
        context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=[
            {
                "type": "computer_call_output",
                "call_id": "call_1",
                "output": {"type": "computer_screenshot", "image_url": "gs://bucket/screenshot.png"},
            }
        ],
    )

    with pytest.raises(InvalidHostedRequest, match="image_url"):
        request.get_input_messages()


def test_input_messages_warn_and_remove_disallowed_uri_parts(caplog: pytest.LogCaptureFixture) -> None:
    context = MagicMock(spec=ResponseContext)
    context.response_id = "outer-id"
    context.conversation_id = None
    context.client_headers = {}
    context.is_recovery = False
    request = ResponsesRequest(
        cast(CreateResponse, {"input": "current"}),
        context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=cast(
            list[Item],
            [
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "keep"},
                        {"type": "input_image", "image_url": "gs://bucket/image.png"},
                    ],
                }
            ],
        ),
    )

    with caplog.at_level("WARNING"):
        messages = request.get_input_messages(allowed_content_types={"text"}, on_disallowed="warn")

    assert [content.text for content in messages[0].contents] == ["keep"]
    assert "content_items=1" in caplog.text
    assert "gs://" not in caplog.text

    request = ResponsesRequest(
        cast(CreateResponse, {"input": "current"}),
        context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=cast(
            list[Item],
            [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": "gs://bucket/image.png"}],
                }
            ],
        ),
    )
    assert request.get_input_messages(on_disallowed="warn") == []


@pytest.mark.parametrize("allowed_uri_schemes", [set(), {"https"}])
@pytest.mark.parametrize("on_disallowed", ["raise", "warn"])
def test_file_data_requires_data_in_the_allowed_uri_schemes(
    response_request_context: MagicMock, allowed_uri_schemes: set[str], on_disallowed: Literal["raise", "warn"]
) -> None:
    request = ResponsesRequest(
        cast(CreateResponse, {"input": "current"}),
        response_request_context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=[
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_file", "file_data": "data:application/pdf;base64,JVBERg=="}],
            }
        ],
    )
    if on_disallowed == "raise":
        with pytest.raises(InvalidHostedRequest, match="file_data"):
            request.get_input_messages(allowed_uri_schemes=allowed_uri_schemes)
    else:
        assert request.get_input_messages(allowed_uri_schemes=allowed_uri_schemes, on_disallowed="warn") == []
    uri = request.get_input_messages(allowed_uri_schemes={"data"})[0].contents[0].uri
    assert uri is not None and uri.startswith("data:")


def test_response_options_normalize_names_and_keep_unconsumed_settings(response_request_context: MagicMock) -> None:
    payload = cast(
        CreateResponse,
        {
            "input": "hello",
            "model": "caller-model",
            "temperature": 0,
            "top_p": None,
            "max_output_tokens": 42,
            "parallel_tool_calls": False,
            "instructions": "caller instructions",
            "metadata": {"source": "caller"},
            "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
            "reasoning": {"effort": "high"},
            "text": {"format": {"type": "json_object"}, "verbosity": "low"},
            "extra_body": {"custom": True},
            "store": True,
            "background": False,
            "stream": True,
            "stream_options": {"include_obfuscation": True},
            "conversation": "conversation",
            "previous_response_id": "previous",
            "agent_reference": {"type": "agent_reference", "name": "agent"},
            "agent_session_id": "session",
        },
    )
    request = ResponsesRequest(
        payload, response_request_context, FoundryRequestScope("sandbox", "user", "call", True), input_items=[]
    )

    assert_type(request.options, ChatOptions)
    assert request.options == {
        "model": "caller-model",
        "temperature": 0,
        "max_tokens": 42,
        "allow_multiple_tool_calls": False,
        "instructions": "caller instructions",
        "metadata": {"source": "caller"},
        "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
        "reasoning": {"effort": "high"},
        "response_format": {"type": "json_object"},
        "text": {"verbosity": "low"},
        "extra_body": {"custom": True},
    }
    request.options["metadata"]["source"] = "changed"
    assert request.raw_request["metadata"] == payload["metadata"] == {"source": "caller"}
    assert request.raw_request["max_output_tokens"] == 42


@pytest.mark.parametrize(
    ("wire", "expected"),
    [
        ("none", "none"),
        ("auto", "auto"),
        ("required", "required"),
        ({"type": "function", "name": "lookup"}, {"mode": "required", "required_function_name": "lookup"}),
        (
            {"type": "allowed_tools", "mode": "auto", "tools": [{"type": "function", "name": "lookup"}]},
            {"mode": "auto", "allowed_tools": ["lookup"]},
        ),
        (
            {"type": "allowed_tools", "mode": "required", "tools": []},
            {"mode": "required", "allowed_tools": []},
        ),
    ],
)
def test_response_options_preserve_tool_choice_constraints(
    wire: Any, expected: Any, response_request_context: MagicMock
) -> None:
    request = ResponsesRequest(
        cast(CreateResponse, {"tool_choice": wire}),
        response_request_context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=[],
    )
    assert request.options["tool_choice"] == expected


@pytest.mark.parametrize(
    "choice",
    [
        {"type": "web_search_preview"},
        {
            "type": "allowed_tools",
            "mode": "required",
            "tools": [{"type": "function", "name": "lookup"}, {"type": "mcp", "server_label": "server"}],
        },
    ],
)
def test_response_options_do_not_weaken_unrepresentable_tool_choices(
    choice: dict[str, Any], response_request_context: MagicMock
) -> None:
    request = ResponsesRequest(
        cast(CreateResponse, {"input": "hello", "tool_choice": choice}),
        response_request_context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=[],
    )
    assert request.raw_request["tool_choice"] == choice
    with pytest.raises(InvalidHostedRequest, match="tool_choice"):
        _ = request.options


def test_response_options_translate_json_schema_without_aliasing_raw_request(
    response_request_context: MagicMock,
) -> None:
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
    request = ResponsesRequest(
        cast(
            CreateResponse,
            {"text": {"format": {"type": "json_schema", "name": "answer", "strict": True, "schema": schema}}},
        ),
        response_request_context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=[],
    )
    assert request.options == {
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "answer", "strict": True, "schema": schema},
        }
    }
    schema["type"] = "array"
    response_format = request.options["response_format"]
    assert isinstance(response_format, dict)
    assert response_format["json_schema"]["schema"]["type"] == "object"
    assert request.raw_request["text"]["format"]["schema"]["type"] == "object"


@pytest.mark.parametrize(
    "payload",
    [
        {"max_output_tokens": 10, "max_tokens": 20},
        {"parallel_tool_calls": True, "allow_multiple_tool_calls": False},
        {"text": {"format": {"type": "json_object"}}, "response_format": {"type": "text"}},
    ],
)
def test_response_options_reject_conflicting_aliases(
    payload: dict[str, Any], response_request_context: MagicMock
) -> None:
    request = ResponsesRequest(
        cast(CreateResponse, payload),
        response_request_context,
        FoundryRequestScope("sandbox", "user", "call", True),
        input_items=[],
    )
    with pytest.raises(InvalidHostedRequest, match="conflicts"):
        _ = request.options


async def test_prepared_input_resolves_references_once_and_keeps_sdk_items_unchanged(
    response_request_context: MagicMock,
) -> None:
    context = response_request_context
    items: list[dict[str, Any]] = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "resolved"}]}
    ]
    context.get_input_items = AsyncMock(return_value=items)
    request = await ResponsesRequest.from_context(
        cast(CreateResponse, {"input": [{"type": "item_reference", "id": "stored"}]}),
        context,
        FoundryRequestScope("sandbox", "user", "call", True),
    )

    assert request.get_input_text() == "resolved"
    assert [message.text for message in request.get_input_messages(allowed_roles={"user"})] == ["resolved"]
    prepared_items = cast(list[dict[str, Any]], request.get_input_items())
    prepared_items[0]["content"][0]["text"] = "changed"
    assert items[0]["content"][0]["text"] == "resolved"
    assert request.raw_request["input"] == [{"type": "item_reference", "id": "stored"}]
    context.get_input_items.assert_awaited_once_with()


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
