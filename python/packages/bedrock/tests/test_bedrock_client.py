# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
from collections import deque
from collections.abc import AsyncGenerator, Callable, MutableMapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from agent_framework import Agent, Content, FunctionTool, Message, ResponseStream
from agent_framework._settings import SecretString
from boto3.session import Session as Boto3Session
from botocore.client import BaseClient

from agent_framework_bedrock import (
    BedrockChatClient,
    BedrockChatOptions,
    BedrockEmbeddingClient,
    BedrockSettings,
)
from agent_framework_bedrock._feature_usage import FeatureIndex


class _StubBedrockRuntime:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def converse(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {
            "modelId": kwargs["modelId"],
            "responseId": "resp-123",
            "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
            "output": {
                "completionReason": "end_turn",
                "message": {
                    "id": "msg-1",
                    "role": "assistant",
                    "content": [{"text": "Bedrock says hi"}],
                },
            },
        }


class _StubEventStream(list[dict[str, Any]]):
    closed = False

    def close(self) -> None:
        self.closed = True


class _StubBedrockStreamRuntime(_StubBedrockRuntime):
    def __init__(self, events: list[dict[str, Any]]) -> None:
        super().__init__()
        self.stream = _StubEventStream(events)

    def converse_stream(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"stream": self.stream}


def _make_client() -> BedrockChatClient:
    """Create a BedrockChatClient with a stub runtime for unit tests."""
    return BedrockChatClient(
        model="amazon.titan-text",
        region="us-west-2",
        client=_StubBedrockRuntime(),  # pyrefly: ignore[bad-argument-type] # ty: ignore[invalid-argument-type] # pyright: ignore[reportArgumentType]
    )


def test_agent_accepts_bedrock_chat_client() -> None:
    client = _make_client()
    agent = Agent(client=client, instructions="test agent")
    assert agent.client is client


@pytest.mark.parametrize("injected", [False, True])
async def test_bedrock_client_context_ownership(injected: bool) -> None:
    runtime = MagicMock(spec=BaseClient)
    session = MagicMock(spec=Boto3Session)
    session.region_name = "us-west-2"
    session.client.return_value = runtime
    client = BedrockChatClient(model="test-model", boto3_session=session, client=runtime if injected else None)
    async with client as entered:
        assert entered is client
        runtime.close.assert_not_called()
    await client.close()
    assert runtime.close.call_count == (0 if injected else 1)


async def test_get_response_invokes_bedrock_runtime() -> None:
    stub = _StubBedrockRuntime()
    client = BedrockChatClient(
        model="amazon.titan-text",
        region="us-west-2",
        client=stub,  # pyrefly: ignore[bad-argument-type] # ty: ignore[invalid-argument-type] # pyright: ignore[reportArgumentType]
    )

    messages = [
        Message(role="system", contents=[Content.from_text(text="You are concise.")]),
        Message(role="user", contents=[Content.from_text(text="hello")]),
    ]

    with patch("agent_framework_bedrock._chat_client.mark_feature_used") as mark_feature_used:
        response = await client.get_response(messages=messages, options={"max_tokens": 32})

    mark_feature_used.assert_called_once_with(FeatureIndex.BEDROCK)
    assert stub.calls, "Expected the runtime client to be called"
    payload = stub.calls[0]
    assert payload["modelId"] == "amazon.titan-text"
    assert payload["messages"][0]["content"][0]["text"] == "hello"
    assert response.messages[0].contents[0].text == "Bedrock says hi"
    assert response.usage_details and response.usage_details["input_token_count"] == 10


class _StubConverseWithoutModelId(_StubBedrockRuntime):
    """Returns the real Converse response shape, which does not echo the model id."""

    def converse(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {
            "output": {"message": {"role": "assistant", "content": [{"text": "hi"}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 3, "outputTokens": 1, "totalTokens": 4},
        }


@pytest.mark.parametrize("client_model", ["amazon.titan-text", None])
async def test_get_response_reports_the_requested_model(client_model: str | None) -> None:
    """A per-call model override must be the model reported on the response, like the streaming path."""
    stub = _StubConverseWithoutModelId()
    client = BedrockChatClient(
        model=client_model,
        region="us-west-2",
        client=stub,  # pyrefly: ignore[bad-argument-type] # ty: ignore[invalid-argument-type] # pyright: ignore[reportArgumentType]
    )

    response = await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text(text="hello")])],
        options={"model": "us.openai.gpt-6-sol"},
    )

    assert stub.calls[0]["modelId"] == "us.openai.gpt-6-sol"
    assert response.model == "us.openai.gpt-6-sol"


class _StubConverseAndStreamWithoutModelId(_StubConverseWithoutModelId):
    def converse_stream(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        events: list[dict[str, Any]] = [
            {"messageStart": {"role": "assistant"}},
            {"contentBlockDelta": {"delta": {"text": "hi"}, "contentBlockIndex": 0}},
            {"contentBlockStop": {"contentBlockIndex": 0}},
            {"messageStop": {"stopReason": "end_turn"}},
        ]
        return {"stream": _StubEventStream(events)}


@pytest.mark.parametrize("stream", [False, True])
async def test_streaming_and_non_streaming_report_the_same_model(stream: bool) -> None:
    """Both paths must report the per-call model override, not the client default."""
    stub = _StubConverseAndStreamWithoutModelId()
    client = BedrockChatClient(
        model="amazon.titan-text",
        region="us-west-2",
        client=stub,  # pyrefly: ignore[bad-argument-type] # ty: ignore[invalid-argument-type] # pyright: ignore[reportArgumentType]
    )
    messages = [Message(role="user", contents=[Content.from_text(text="hello")])]

    if stream:
        response_stream = client.get_response(messages=messages, options={"model": "us.openai.gpt-6-sol"}, stream=True)
        response = await response_stream.get_final_response()
    else:
        response = await client.get_response(messages=messages, options={"model": "us.openai.gpt-6-sol"})

    assert stub.calls[0]["modelId"] == "us.openai.gpt-6-sol"
    assert response.text == "hi"
    assert response.model == "us.openai.gpt-6-sol"


async def test_stream_yields_updates_as_converse_stream_events_arrive() -> None:
    """stream=True should use ConverseStream and yield text, tool call, finish and usage updates per event."""
    stub = _StubBedrockStreamRuntime([
        {"messageStart": {"role": "assistant"}},
        {"contentBlockDelta": {"delta": {"text": "Checking"}, "contentBlockIndex": 0}},
        {"contentBlockDelta": {"delta": {"text": " the weather."}, "contentBlockIndex": 0}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {
            "contentBlockStart": {
                "start": {"toolUse": {"toolUseId": "call-1", "name": "get_weather"}},
                "contentBlockIndex": 1,
            }
        },
        {"contentBlockDelta": {"delta": {"toolUse": {"input": '{"city":'}}, "contentBlockIndex": 1}},
        {"contentBlockDelta": {"delta": {"toolUse": {"input": ' "Rome"}'}}, "contentBlockIndex": 1}},
        {"contentBlockStop": {"contentBlockIndex": 1}},
        {"messageStop": {"stopReason": "tool_use"}},
        {
            "metadata": {
                "usage": {"inputTokens": 47, "outputTokens": 18, "totalTokens": 65},
                "metrics": {"latencyMs": 9},
            }
        },
    ])
    client = BedrockChatClient(
        model="us.openai.gpt-6-sol",
        region="us-east-1",
        client=stub,  # pyrefly: ignore[bad-argument-type] # ty: ignore[invalid-argument-type] # pyright: ignore[reportArgumentType]
    )

    stream = client._inner_get_response(
        messages=[Message(role="user", contents=[Content.from_text(text="Weather in Rome?")])], options={}, stream=True
    )
    assert isinstance(stream, ResponseStream)
    updates = [update async for update in stream]
    response = await stream.get_final_response()

    assert [update.text for update in updates if update.text] == ["Checking", " the weather."]
    assert all(update.role == "assistant" for update in updates)
    streamed_contents = [content for update in updates for content in update.contents]
    assert all(content.merge_mode == "append" for content in streamed_contents if content.type == "text")
    assert all(content.merge_mode == "append" for content in streamed_contents if content.type == "function_call")
    assert all(content.merge_mode == "replace" for content in streamed_contents if content.type == "usage")
    assert response.text == "Checking the weather."
    function_call = next(content for content in response.messages[0].contents if content.type == "function_call")
    assert function_call.call_id == "call-1"
    assert function_call.name == "get_weather"
    assert function_call.parse_arguments() == {"city": "Rome"}
    assert response.finish_reason == "tool_calls"
    assert response.usage_details and response.usage_details["output_token_count"] == 18
    assert response.model == "us.openai.gpt-6-sol"
    assert stub.stream.closed


def test_process_converse_response_parses_reasoning_content() -> None:
    client = _make_client()

    response = client._process_converse_response({
        "output": {
            "message": {
                "role": "assistant",
                "content": [
                    {"reasoningContent": {"reasoningText": {"text": "Need the weather tool.", "signature": "sig-1"}}},
                    {"toolUse": {"toolUseId": "call-1", "name": "get_weather", "input": {"city": "Paris"}}},
                ],
            }
        },
        "stopReason": "tool_use",
    })

    reasoning, function_call = response.messages[0].contents
    assert reasoning.type == "text_reasoning"
    assert reasoning.text == "Need the weather tool."
    assert reasoning.protected_data == "sig-1"
    assert function_call.type == "function_call"


async def test_stream_merges_reasoning_text_and_signature() -> None:
    stub = _StubBedrockStreamRuntime([
        {"contentBlockDelta": {"delta": {"reasoningContent": {"text": "Let me "}}, "contentBlockIndex": 0}},
        {"contentBlockDelta": {"delta": {"reasoningContent": {"text": "think."}}, "contentBlockIndex": 0}},
        {"contentBlockDelta": {"delta": {"reasoningContent": {"signature": "sig-1"}}, "contentBlockIndex": 0}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"contentBlockDelta": {"delta": {"text": "Done."}, "contentBlockIndex": 1}},
        {"messageStop": {"stopReason": "end_turn"}},
    ])
    client = BedrockChatClient(
        model="anthropic.claude-sonnet-4",
        region="us-east-1",
        client=stub,  # pyrefly: ignore[bad-argument-type] # ty: ignore[invalid-argument-type] # pyright: ignore[reportArgumentType]
    )

    stream = client._inner_get_response(
        messages=[Message(role="user", contents=[Content.from_text(text="hi")])], options={}, stream=True
    )
    assert isinstance(stream, ResponseStream)
    async for _ in stream:
        pass
    response = await stream.get_final_response()

    reasoning = [content for content in response.messages[0].contents if content.type == "text_reasoning"]
    assert len(reasoning) == 1
    assert reasoning[0].text == "Let me think."
    assert reasoning[0].protected_data == "sig-1"
    assert response.text == "Done."


def test_prepare_bedrock_messages_sends_reasoning_back_with_tool_use() -> None:
    """Extended thinking with tool use fails unless the signed reasoning is replayed before the toolUse block."""
    client = _make_client()
    messages = [
        Message(role="user", contents=[Content.from_text(text="Weather in Paris?")]),
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(text="Need the weather tool.", protected_data="sig-1"),
                Content.from_function_call(call_id="call-1", name="get_weather", arguments={"city": "Paris"}),
            ],
        ),
        Message(role="tool", contents=[Content.from_function_result(call_id="call-1", result="88F")]),
    ]

    _, conversation = client._prepare_bedrock_messages(messages)

    assert conversation[1]["content"][0] == {
        "reasoningContent": {"reasoningText": {"text": "Need the weather tool.", "signature": "sig-1"}}
    }
    assert "toolUse" in conversation[1]["content"][1]


def test_prepare_bedrock_messages_skips_reasoning_outside_assistant_messages() -> None:
    client = _make_client()
    messages = [
        Message(
            role="user",
            contents=[Content.from_text(text="hi"), Content.from_text_reasoning(text="not from the model")],
        )
    ]

    _, conversation = client._prepare_bedrock_messages(messages)

    assert conversation[0]["content"] == [{"text": "hi"}]


async def test_stream_keeps_consecutive_reasoning_blocks_separate() -> None:
    """Each streamed reasoning block must keep its own text and signature when replayed."""
    stub = _StubBedrockStreamRuntime([
        {"contentBlockDelta": {"delta": {"reasoningContent": {"text": "First "}}, "contentBlockIndex": 0}},
        {"contentBlockDelta": {"delta": {"reasoningContent": {"text": "thought."}}, "contentBlockIndex": 0}},
        {"contentBlockDelta": {"delta": {"reasoningContent": {"signature": "sig-1"}}, "contentBlockIndex": 0}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"contentBlockDelta": {"delta": {"reasoningContent": {"text": "Second thought."}}, "contentBlockIndex": 1}},
        {"contentBlockDelta": {"delta": {"reasoningContent": {"signature": "sig-2"}}, "contentBlockIndex": 1}},
        {"contentBlockStop": {"contentBlockIndex": 1}},
        {
            "contentBlockStart": {
                "start": {"toolUse": {"toolUseId": "call-1", "name": "get_weather"}},
                "contentBlockIndex": 2,
            }
        },
        {"contentBlockDelta": {"delta": {"toolUse": {"input": '{"city": "Paris"}'}}, "contentBlockIndex": 2}},
        {"messageStop": {"stopReason": "tool_use"}},
    ])
    client = BedrockChatClient(
        model="anthropic.claude-sonnet-4",
        region="us-east-1",
        client=stub,  # pyrefly: ignore[bad-argument-type] # ty: ignore[invalid-argument-type] # pyright: ignore[reportArgumentType]
    )

    stream = client._inner_get_response(
        messages=[Message(role="user", contents=[Content.from_text(text="Weather in Paris?")])],
        options={},
        stream=True,
    )
    assert isinstance(stream, ResponseStream)
    async for _ in stream:
        pass
    response = await stream.get_final_response()

    reasoning = [content for content in response.messages[0].contents if content.type == "text_reasoning"]
    assert [(content.text, content.protected_data) for content in reasoning] == [
        ("First thought.", "sig-1"),
        ("Second thought.", "sig-2"),
    ]

    _, conversation = client._prepare_bedrock_messages(response.messages)
    assert conversation[0]["content"][:2] == [
        {"reasoningContent": {"reasoningText": {"text": "First thought.", "signature": "sig-1"}}},
        {"reasoningContent": {"reasoningText": {"text": "Second thought.", "signature": "sig-2"}}},
    ]
    assert "toolUse" in conversation[0]["content"][2]


def test_redacted_reasoning_content_is_replayed_unchanged() -> None:
    client = _make_client()
    redacted = b"\x00\x01encrypted-reasoning\xff"

    response = client._process_converse_response({
        "output": {
            "message": {
                "role": "assistant",
                "content": [
                    {"reasoningContent": {"redactedContent": redacted}},
                    {"toolUse": {"toolUseId": "call-1", "name": "get_weather", "input": {"city": "Paris"}}},
                ],
            }
        },
        "stopReason": "tool_use",
    })

    reasoning = response.messages[0].contents[0]
    assert reasoning.type == "text_reasoning"
    assert reasoning.text is None
    assert reasoning.additional_properties["bedrock"]["redacted_reasoning"] is True
    assert reasoning.additional_properties["bedrock.redacted_reasoning"] is True

    _, conversation = client._prepare_bedrock_messages(response.messages)
    assert conversation[0]["content"][0] == {"reasoningContent": {"redactedContent": redacted}}
    assert "toolUse" in conversation[0]["content"][1]


@pytest.mark.parametrize(
    "additional_properties",
    [
        {"bedrock": {"redacted_reasoning": True}},
        {"bedrock.redacted_reasoning": True},
    ],
)
def test_redacted_reasoning_replay_accepts_canonical_and_legacy_metadata(
    additional_properties: dict[str, Any],
) -> None:
    client = _make_client()
    redacted = b"encrypted-reasoning"
    content = Content.from_text_reasoning(
        protected_data=base64.b64encode(redacted).decode("utf-8"),
        additional_properties=additional_properties,
    )

    block = client._convert_content_to_bedrock_block(content)

    assert block == {"reasoningContent": {"redactedContent": redacted}}


async def test_stream_redacted_reasoning_content_is_replayed_unchanged() -> None:
    stub = _StubBedrockStreamRuntime([
        {
            "contentBlockDelta": {
                "delta": {"reasoningContent": {"redactedContent": b"\x00\x01part"}},
                "contentBlockIndex": 0,
            }
        },
        {
            "contentBlockDelta": {
                "delta": {"reasoningContent": {"redactedContent": b"-two\xff"}},
                "contentBlockIndex": 0,
            }
        },
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"contentBlockDelta": {"delta": {"reasoningContent": {"text": "Visible."}}, "contentBlockIndex": 1}},
        {"contentBlockDelta": {"delta": {"reasoningContent": {"signature": "sig-1"}}, "contentBlockIndex": 1}},
        {"contentBlockStop": {"contentBlockIndex": 1}},
        {"contentBlockDelta": {"delta": {"text": "Done."}, "contentBlockIndex": 2}},
        {"messageStop": {"stopReason": "end_turn"}},
    ])
    client = BedrockChatClient(
        model="anthropic.claude-3-7-sonnet",
        region="us-east-1",
        client=stub,  # pyrefly: ignore[bad-argument-type] # ty: ignore[invalid-argument-type] # pyright: ignore[reportArgumentType]
    )

    stream = client._inner_get_response(
        messages=[Message(role="user", contents=[Content.from_text(text="hi")])], options={}, stream=True
    )
    assert isinstance(stream, ResponseStream)
    async for _ in stream:
        pass
    response = await stream.get_final_response()

    _, conversation = client._prepare_bedrock_messages(response.messages)
    assert conversation[0]["content"] == [
        {"reasoningContent": {"redactedContent": b"\x00\x01part-two\xff"}},
        {"reasoningContent": {"reasoningText": {"text": "Visible.", "signature": "sig-1"}}},
        {"text": "Done."},
    ]


def test_build_request_requires_non_system_messages() -> None:
    client = BedrockChatClient(
        model="amazon.titan-text",
        region="us-west-2",
        client=_StubBedrockRuntime(),  # pyrefly: ignore[bad-argument-type] # ty: ignore[invalid-argument-type] # pyright: ignore[reportArgumentType]
    )

    messages = [Message(role="system", contents=[Content.from_text(text="Only system text")])]

    with pytest.raises(ValueError):
        client._prepare_options(messages, {})


def test_prepare_options_tool_choice_none_omits_tool_config() -> None:
    """When tool_choice='none', toolConfig must be omitted entirely.

    Bedrock's Converse API only accepts 'auto', 'any', or 'tool' as valid
    toolChoice keys. Sending {"none": {}} causes a ParamValidationError.
    The fix omits toolConfig so the model won't attempt tool calls.

    Fixes #4529.
    """
    client = _make_client()
    messages = [Message(role="user", contents=[Content.from_text(text="hello")])]

    # Even when tools are provided, tool_choice="none" should strip toolConfig
    options: dict[str, Any] = {
        "tool_choice": "none",
        "tools": [
            {"toolSpec": {"name": "get_weather", "description": "Get weather", "inputSchema": {"json": {}}}},
        ],
    }

    request = client._prepare_options(messages, options)

    assert "toolConfig" not in request, (
        f"toolConfig should be omitted when tool_choice='none', got: {request.get('toolConfig')}"
    )


def test_prepare_options_tool_choice_auto_includes_tool_config() -> None:
    """When tool_choice='auto', toolConfig.toolChoice should be {'auto': {}}."""
    client = _make_client()
    messages = [Message(role="user", contents=[Content.from_text(text="hello")])]

    options: dict[str, Any] = {
        "tool_choice": "auto",
        "tools": [
            {"toolSpec": {"name": "get_weather", "description": "Get weather", "inputSchema": {"json": {}}}},
        ],
    }

    request = client._prepare_options(messages, options)

    assert "toolConfig" in request
    assert request["toolConfig"]["toolChoice"] == {"auto": {}}


def test_prepare_options_tool_choice_required_includes_any() -> None:
    """When tool_choice='required' (no specific function), toolChoice should be {'any': {}}."""
    client = _make_client()
    messages = [Message(role="user", contents=[Content.from_text(text="hello")])]

    options: dict[str, Any] = {
        "tool_choice": "required",
        "tools": [
            {"toolSpec": {"name": "get_weather", "description": "Get weather", "inputSchema": {"json": {}}}},
        ],
    }

    request = client._prepare_options(messages, options)

    assert "toolConfig" in request
    assert request["toolConfig"]["toolChoice"] == {"any": {}}


def test_prepare_options_tool_choice_auto_without_tools_omits_tool_config() -> None:
    """When tool_choice='auto' but no tools are provided, toolConfig must be omitted.

    Without tools, setting toolChoice would cause a ParamValidationError from Bedrock.
    """
    client = _make_client()
    messages = [Message(role="user", contents=[Content.from_text(text="hello")])]

    options: dict[str, Any] = {
        "tool_choice": "auto",
    }

    request = client._prepare_options(messages, options)

    assert "toolConfig" not in request, (
        f"toolConfig should be omitted when no tools are provided, got: {request.get('toolConfig')}"
    )


def test_prepare_options_tool_choice_required_without_tools_raises() -> None:
    """When tool_choice='required' but no tools are provided, a ValueError must be raised."""
    client = _make_client()
    messages = [Message(role="user", contents=[Content.from_text(text="hello")])]

    options: dict[str, Any] = {
        "tool_choice": "required",
    }

    with pytest.raises(ValueError, match="tool_choice='required' requires at least one tool"):
        client._prepare_options(messages, options)


def test_process_converse_response_preserves_non_ascii_in_json_block() -> None:
    """Non-ASCII text in a Bedrock ``json`` content block must be preserved, not \\uXXXX-escaped.

    The Converse API can return structured ``json`` content blocks. These are serialized to
    text via ``json.dumps``; without ``ensure_ascii=False`` CJK characters and emoji are escaped
    to ``\\uXXXX`` sequences and surface garbled to the user.
    """
    client = _make_client()
    json_payload = {"greeting": "你好世界", "emoji": "🎉"}
    response: dict[str, Any] = {
        "modelId": "amazon.titan-text",
        "output": {
            "completionReason": "end_turn",
            "message": {
                "role": "assistant",
                "content": [{"json": json_payload}],
            },
        },
    }

    chat_response = client._process_converse_response(response)

    text = chat_response.messages[0].text
    assert "你好世界" in text
    assert "🎉" in text
    # Must not be escaped to Unicode code points.
    assert "\\u" not in text
    # Serialized text must remain valid JSON that round-trips to the original payload.
    assert json.loads(text) == json_payload


def test_parse_usage_surfaces_cache_tokens() -> None:
    """Bedrock Converse reports cache token counts when prompt caching is used."""
    client = _make_client()

    details = client._parse_usage({
        "inputTokens": 10,
        "outputTokens": 5,
        "totalTokens": 15,
        "cacheReadInputTokens": 8,
        "cacheWriteInputTokens": 3,
    })

    assert details is not None
    # inputTokens (10) + cacheReadInputTokens (8) + cacheWriteInputTokens (3) = 21
    assert details["input_token_count"] == 21
    assert details["cache_read_input_token_count"] == 8
    assert details["cache_creation_input_token_count"] == 3


def test_parse_usage_returns_none_when_no_recognized_keys() -> None:
    """A truthy usage payload with no recognized keys yields None, not an empty mapping."""
    client = _make_client()

    assert client._parse_usage({"unexpected": 1}) is None
    assert client._parse_usage({}) is None
    assert client._parse_usage(None) is None


class _FakeSession:
    def __init__(self, region_name: str | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.region_name = region_name

    def client(self, service_name: str, *, region_name: str, config: Any) -> _StubBedrockRuntime:
        self.calls.append({"service_name": service_name, "region_name": region_name, "config": config})
        return _StubBedrockRuntime()


def test_init_uses_boto3_session_when_runtime_client_not_supplied() -> None:
    """BedrockChatClient should build a runtime client from a provided boto3 session."""
    session = _FakeSession()

    client = BedrockChatClient(
        model="amazon.titan-text",
        region="us-west-2",
        boto3_session=cast(Boto3Session, session),
    )

    assert isinstance(client._bedrock_client, _StubBedrockRuntime)
    assert session.calls == [
        {
            "service_name": "bedrock-runtime",
            "region_name": "us-west-2",
            "config": session.calls[0]["config"],
        }
    ]


@pytest.mark.parametrize(
    ("region", "env_region", "session_region", "expected_region"),
    [
        (None, None, "eu-west-1", "eu-west-1"),
        ("us-west-2", "ap-south-1", "eu-west-1", "us-west-2"),
        (None, "ap-south-1", "eu-west-1", "eu-west-1"),
        (None, "ap-south-1", None, "ap-south-1"),
        (None, None, None, "us-east-1"),
    ],
    ids=["session-region", "region-argument-wins", "session-region-beats-env", "env-region", "default-region"],
)
def test_init_resolves_region_with_boto3_session(
    monkeypatch: pytest.MonkeyPatch,
    region: str | None,
    env_region: str | None,
    session_region: str | None,
    expected_region: str,
) -> None:
    """The region argument wins, then the provided session's region, then BEDROCK_REGION, then the default."""
    if env_region:
        monkeypatch.setenv("BEDROCK_REGION", env_region)
    else:
        monkeypatch.delenv("BEDROCK_REGION", raising=False)
    session = _FakeSession(region_name=session_region)

    client = BedrockChatClient(model="amazon.titan-text", region=region, boto3_session=cast(Boto3Session, session))

    assert session.calls[0]["region_name"] == expected_region
    assert client.region == expected_region
    assert client.service_url() == f"https://bedrock-runtime.{expected_region}.amazonaws.com"


def test_init_ignores_boto3_session_region_when_runtime_client_supplied(monkeypatch: pytest.MonkeyPatch) -> None:
    """A preconfigured runtime client wins, so the unused session should not change the reported region."""
    monkeypatch.delenv("BEDROCK_REGION", raising=False)
    session = _FakeSession(region_name="eu-west-1")

    client = BedrockChatClient(
        model="amazon.titan-text",
        client=cast(BaseClient, _StubBedrockRuntime()),
        boto3_session=cast(Boto3Session, session),
    )

    assert session.calls == []
    assert client.region == "us-east-1"
    assert client.service_url() == "https://bedrock-runtime.us-east-1.amazonaws.com"


def test_init_reports_region_of_supplied_runtime_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """A preconfigured runtime client defines the region, so BEDROCK_REGION should not change it."""
    monkeypatch.setenv("BEDROCK_REGION", "ap-south-1")
    runtime = _StubBedrockRuntime()
    setattr(runtime, "meta", MagicMock(region_name="eu-west-1"))  # noqa: B010

    client = BedrockChatClient(model="amazon.titan-text", client=cast(BaseClient, runtime))

    assert client.region == "eu-west-1"
    assert client.service_url() == "https://bedrock-runtime.eu-west-1.amazonaws.com"


@pytest.mark.parametrize("secret_type", [str, SecretString], ids=["str", "secret"])
@pytest.mark.parametrize(
    ("client_type", "module"),
    [(BedrockChatClient, "_chat_client"), (BedrockEmbeddingClient, "_embedding_client")],
    ids=["chat", "embedding"],
)
def test_constructor_unwraps_session_credentials(
    secret_type: type[str] | type[SecretString],
    client_type: type[BedrockChatClient] | type[BedrockEmbeddingClient],
    module: str,
) -> None:
    session = MagicMock(region_name="eu-west-1")
    session.client.return_value = _StubBedrockRuntime()
    with patch(f"agent_framework_bedrock.{module}.Boto3Session", return_value=session) as session_cls:
        client = client_type(
            model="test-model",
            region="eu-west-1",
            access_key=secret_type("access"),
            secret_key=secret_type("secret"),
            session_token=secret_type("token"),
        )

    assert client.model == "test-model"
    session_cls.assert_called_once_with(
        region_name="eu-west-1",
        aws_access_key_id="access",
        aws_secret_access_key="secret",
        aws_session_token="token",
    )
    assert all(type(value) is str for value in session_cls.call_args.kwargs.values())


def test_create_session_uses_secret_values() -> None:
    """Bedrock session creation should unwrap configured secret values."""
    settings: BedrockSettings = {
        "region": "eu-west-1",
        "access_key": SecretString("access"),
        "secret_key": SecretString("secret"),
        "session_token": SecretString("token"),
    }

    with patch("agent_framework_bedrock._chat_client.Boto3Session", return_value=MagicMock()) as session_cls:
        BedrockChatClient._create_session(settings)

    session_cls.assert_called_once_with(
        region_name="eu-west-1",
        aws_access_key_id="access",
        aws_secret_access_key="secret",
        aws_session_token="token",
    )
    assert all(type(value) is str for value in session_cls.call_args.kwargs.values())
    assert isinstance(settings["secret_key"], SecretString)
    assert str(settings["secret_key"]) == "**********"


def test_invoke_converse_requires_mapping_response() -> None:
    """Non-mapping Bedrock responses should be rejected."""

    class _BadRuntime:
        def converse(self, **_: Any) -> list[str]:
            return ["not", "a", "mapping"]

    from agent_framework.exceptions import ChatClientInvalidResponseException

    client = BedrockChatClient(
        model="amazon.titan-text",
        region="us-west-2",
        client=cast(BaseClient, _BadRuntime()),
    )

    with pytest.raises(ChatClientInvalidResponseException, match="must be a mapping"):
        client._invoke_converse({"modelId": "amazon.titan-text"})


def test_prepare_options_requires_model_when_unset() -> None:
    """Preparing options without a configured model should raise."""
    client = _make_client()
    client.model = None  # type: ignore[assignment]

    with pytest.raises(ValueError, match="Bedrock model is required"):
        client._prepare_options([Message(role="user", contents=[Content.from_text(text="hello")])], {})


def test_prepare_options_adds_instructions_and_sampling_settings() -> None:
    """Instructions and inference settings should be translated into Bedrock request fields."""
    client = _make_client()
    messages = [
        Message(role="system", contents=[Content.from_text(text="Original system prompt")]),
        Message(role="user", contents=[Content.from_text(text="hello")]),
    ]

    request = client._prepare_options(
        messages,
        {
            "instructions": "Runtime instructions",
            "temperature": 0.2,
            "top_p": 0.9,
            "stop": ["DONE"],
            "max_tokens": 5,
        },
    )

    assert request["system"] == [{"text": "Runtime instructions"}, {"text": "Original system prompt"}]
    assert request["inferenceConfig"] == {
        "maxTokens": 5,
        "temperature": 0.2,
        "topP": 0.9,
        "stopSequences": ["DONE"],
    }


def test_prepare_options_single_stop_string_becomes_list() -> None:
    """stopSequences only accepts a list, so a single stop string is wrapped."""
    client = _make_client()
    messages = [Message(role="user", contents=[Content.from_text(text="hello")])]

    request = client._prepare_options(messages, {"stop": "DONE"})

    assert request["inferenceConfig"]["stopSequences"] == ["DONE"]


async def test_get_response_forwards_bedrock_specific_options() -> None:
    """Bedrock-specific options should reach the Converse request as top-level fields."""
    stub = _StubBedrockRuntime()
    client = BedrockChatClient(
        model="us.openai.gpt-6-sol",
        region="us-east-1",
        client=stub,  # pyrefly: ignore[bad-argument-type] # ty: ignore[invalid-argument-type] # pyright: ignore[reportArgumentType]
    )
    bedrock_options: BedrockChatOptions = {
        "additionalModelRequestFields": {"reasoning": {"effort": "low"}},
        "guardrailConfig": {"guardrailIdentifier": "gr-123", "guardrailVersion": "1"},
        "performanceConfig": {"latency": "optimized"},
        "requestMetadata": {"tenant": "contoso"},
        "promptVariables": {"topic": {"text": "hash maps"}},
    }

    await client.get_response(
        [Message(role="user", contents=[Content.from_text(text="hello")])], options=bedrock_options
    )

    payload = stub.calls[0]
    assert {key: payload.get(key) for key in bedrock_options} == bedrock_options


async def test_guardrail_stream_processing_mode_is_sent_only_to_converse_stream() -> None:
    """ConverseStream accepts streamProcessingMode and Converse rejects it, so only the Converse request drops it."""
    stub = _StubBedrockStreamRuntime([{"messageStop": {"stopReason": "end_turn"}}])
    client = BedrockChatClient(
        model="us.openai.gpt-6-sol",
        region="us-east-1",
        client=stub,  # pyrefly: ignore[bad-argument-type] # ty: ignore[invalid-argument-type] # pyright: ignore[reportArgumentType]
    )
    messages = [Message(role="user", contents=[Content.from_text(text="hello")])]
    options: BedrockChatOptions = {
        "guardrailConfig": {"guardrailIdentifier": "gr-123", "guardrailVersion": "1", "streamProcessingMode": "async"}
    }

    await client.get_response(messages, options=options)
    stream = client._inner_get_response(messages=messages, options=options, stream=True)
    assert isinstance(stream, ResponseStream)
    _ = [update async for update in stream]

    assert stub.calls[0]["guardrailConfig"] == {"guardrailIdentifier": "gr-123", "guardrailVersion": "1"}
    assert stub.calls[1]["guardrailConfig"] == options["guardrailConfig"]
    assert options["guardrailConfig"]["streamProcessingMode"] == "async"


def test_prepare_options_prompt_management_arn_omits_fields_converse_rejects(caplog: pytest.LogCaptureFixture) -> None:
    """Converse rejects inferenceConfig, system, toolConfig and additionalModelRequestFields with a prompt ARN."""
    client = _make_client()
    client.model = "arn:aws:bedrock:us-east-1:123456789012:prompt/PROMPT1234:1"
    messages = [Message(role="user", contents=[Content.from_text(text="hello")])]
    variables: BedrockChatOptions = {"promptVariables": {"topic": {"text": "hash maps"}}}

    with caplog.at_level("WARNING", logger="agent_framework.bedrock"):
        request = client._prepare_options(messages, variables)
    assert set(request) == {"modelId", "messages", "promptVariables"}
    assert not caplog.records  # the client's default maxTokens is dropped without a warning

    caller_set: BedrockChatOptions = {
        **variables,
        "instructions": "Be brief.",
        "temperature": 0.2,
        "tools": [{"toolSpec": {"name": "get_weather", "description": "Get weather", "inputSchema": {"json": {}}}}],
        "additionalModelRequestFields": {"reasoning": {"effort": "low"}},
    }
    with caplog.at_level("WARNING", logger="agent_framework.bedrock"):
        request = client._prepare_options(messages, caller_set)
    assert set(request) == {"modelId", "messages", "promptVariables"}
    assert "inferenceConfig, system, toolConfig, additionalModelRequestFields" in caplog.text


def test_prepare_options_unsupported_tool_mode_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unexpected tool modes should raise a clear error."""
    from agent_framework_bedrock import _chat_client as chat_client_module

    client = _make_client()
    monkeypatch.setattr(chat_client_module, "validate_tool_mode", lambda _: {"mode": "unexpected"})

    with pytest.raises(ValueError, match="Unsupported tool mode for Bedrock: unexpected"):
        client._prepare_options(
            [Message(role="user", contents=[Content.from_text(text="hello")])],
            {"tool_choice": "auto"},
        )


def test_prepare_bedrock_messages_skips_unsupported_content_and_unmatched_tool_results() -> None:
    """Unsupported user content and orphaned tool results should be dropped."""
    client = _make_client()
    messages = [
        Message(role="user", contents=[Content.from_data(data=b"x", media_type="application/octet-stream")]),
        Message(role="tool", contents=[Content.from_function_result(call_id="call-1", result={"answer": 42})]),
        Message(role="user", contents=[Content.from_text(text="hello")]),
    ]

    prompts, conversation = client._prepare_bedrock_messages(messages)

    assert prompts == []
    assert conversation == [{"role": "user", "content": [{"text": "hello"}]}]


@pytest.mark.parametrize(
    ("media_type", "image_format"),
    [("image/png", "png"), ("image/jpeg", "jpeg"), ("image/jpg", "jpeg"), ("IMAGE/PNG", "png")],
)
async def test_get_response_sends_user_images_as_image_blocks(media_type: str, image_format: str) -> None:
    """Image data in a user message should be sent as a Converse image block."""
    stub = _StubBedrockRuntime()
    client = BedrockChatClient(
        model="us.openai.gpt-6-sol",
        region="us-east-1",
        client=stub,  # pyrefly: ignore[bad-argument-type] # ty: ignore[invalid-argument-type] # pyright: ignore[reportArgumentType]
    )
    image_bytes = b"fake-image-bytes"
    message = Message(
        role="user",
        contents=[
            Content.from_text(text="What color is this image?"),
            Content.from_data(data=image_bytes, media_type=media_type),
        ],
    )

    await client.get_response([message])

    assert stub.calls[0]["messages"][0]["content"] == [
        {"text": "What color is this image?"},
        {"image": {"format": image_format, "source": {"bytes": image_bytes}}},
    ]


def test_prepare_bedrock_messages_skips_images_outside_user_messages() -> None:
    """Image data in assistant messages should still be skipped."""
    client = _make_client()
    messages = [
        Message(role="user", contents=[Content.from_text(text="Draw a square.")]),
        Message(
            role="assistant",
            contents=[Content.from_text(text="Here it is."), Content.from_data(data=b"x", media_type="image/png")],
        ),
    ]

    _, conversation = client._prepare_bedrock_messages(messages)

    assert conversation[1] == {"role": "assistant", "content": [{"text": "Here it is."}]}


@pytest.mark.parametrize("media_type", ["image/bmp", "image/svg+xml"])
def test_prepare_bedrock_messages_skips_unsupported_image_formats(
    media_type: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Images in formats Converse rejects should be skipped with a warning so the rest of the request still works."""
    client = _make_client()
    message = Message(
        role="user",
        contents=[Content.from_text(text="Describe this."), Content.from_data(data=b"x", media_type=media_type)],
    )

    with caplog.at_level(logging.WARNING, logger="agent_framework.bedrock"):
        _, conversation = client._prepare_bedrock_messages([message])

    assert conversation == [{"role": "user", "content": [{"text": "Describe this."}]}]
    assert media_type in caplog.text


def test_align_tool_results_handles_pending_edge_cases() -> None:
    """Tool result alignment should preserve valid blocks and drop invalid or extra results."""
    client = _make_client()
    mixed_blocks = cast(
        list[dict[str, Any]],
        [
            "keep-me",
            {"text": "note"},
            {"toolResult": {"content": []}},
            {"toolResult": {"content": []}},
        ],
    )

    aligned = client._align_tool_results_with_pending(
        mixed_blocks,
        deque(["call-1"]),
    )
    unmatched = client._align_tool_results_with_pending(
        [{"toolResult": {"toolUseId": "other", "content": []}}],
        deque(["call-1"]),
    )

    assert aligned[0] == "keep-me"
    assert aligned[1] == {"text": "note"}
    assert aligned[2]["toolResult"]["toolUseId"] == "call-1"
    assert len(aligned) == 3
    assert unmatched == []


def test_prepare_bedrock_messages_preserves_separate_parallel_tool_results() -> None:
    """Parallel tool results arriving as separate tool messages must not be lost."""
    client = _make_client()
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_function_call(call_id="c1", name="tool_a", arguments='{"arg": "value1"}'),
                Content.from_function_call(call_id="c2", name="tool_b", arguments='{"arg": "value2"}'),
            ],
        ),
        Message(role="tool", contents=[Content.from_function_result(call_id="c1", result="result1")]),
        Message(role="tool", contents=[Content.from_function_result(call_id="c2", result="result2")]),
    ]

    _, conversation = client._prepare_bedrock_messages(messages)

    # Should have assistant message with toolUse blocks and one user message with both toolResult blocks
    assert len(conversation) == 2
    assert conversation[0]["role"] == "assistant"
    assert len(conversation[0]["content"]) == 2
    assert conversation[0]["content"][0]["toolUse"]["toolUseId"] == "c1"
    assert conversation[0]["content"][1]["toolUse"]["toolUseId"] == "c2"

    assert conversation[1]["role"] == "user"
    assert len(conversation[1]["content"]) == 2
    assert conversation[1]["content"][0]["toolResult"]["toolUseId"] == "c1"
    assert conversation[1]["content"][1]["toolResult"]["toolUseId"] == "c2"


def test_prepare_bedrock_messages_rejects_duplicate_and_unknown_tool_results() -> None:
    """Duplicate tool results must be deduplicated; unknown IDs must be rejected."""
    client = _make_client()
    messages = [
        Message(
            role="assistant",
            contents=[Content.from_function_call(call_id="c1", name="tool_a", arguments="{}")],
        ),
        Message(role="tool", contents=[Content.from_function_result(call_id="c1", result="result1")]),
        Message(role="tool", contents=[Content.from_function_result(call_id="c1", result="result1")]),
        Message(role="tool", contents=[Content.from_function_result(call_id="unknown-id", result="result2")]),
    ]

    _, conversation = client._prepare_bedrock_messages(messages)

    # Should have assistant message and one user message with a single toolResult (c1)
    assert len(conversation) == 2
    assert conversation[0]["role"] == "assistant"
    assert conversation[1]["role"] == "user"
    assert len(conversation[1]["content"]) == 1
    assert conversation[1]["content"][0]["toolResult"]["toolUseId"] == "c1"


def test_prepare_bedrock_messages_handles_single_tool_call() -> None:
    """Single tool calls must continue working correctly."""
    client = _make_client()
    messages = [
        Message(
            role="assistant",
            contents=[Content.from_function_call(call_id="c1", name="tool_a", arguments="{}")],
        ),
        Message(role="tool", contents=[Content.from_function_result(call_id="c1", result="result1")]),
    ]

    _, conversation = client._prepare_bedrock_messages(messages)

    assert len(conversation) == 2
    assert conversation[0]["role"] == "assistant"
    assert conversation[1]["role"] == "user"
    assert len(conversation[1]["content"]) == 1
    assert conversation[1]["content"][0]["toolResult"]["toolUseId"] == "c1"


def test_prepare_bedrock_messages_handles_parallel_results_in_one_message() -> None:
    """Parallel tool results in a single tool message must continue working."""
    client = _make_client()
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_function_call(call_id="c1", name="tool_a", arguments="{}"),
                Content.from_function_call(call_id="c2", name="tool_b", arguments="{}"),
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_function_result(call_id="c1", result="result1"),
                Content.from_function_result(call_id="c2", result="result2"),
            ],
        ),
    ]

    _, conversation = client._prepare_bedrock_messages(messages)

    assert len(conversation) == 2
    assert conversation[0]["role"] == "assistant"
    assert conversation[1]["role"] == "user"
    assert len(conversation[1]["content"]) == 2
    assert conversation[1]["content"][0]["toolResult"]["toolUseId"] == "c1"
    assert conversation[1]["content"][1]["toolResult"]["toolUseId"] == "c2"


def test_prepare_bedrock_messages_handles_three_parallel_separate_results() -> None:
    """Three or more parallel tool calls with separate results must all be preserved."""
    client = _make_client()
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_function_call(call_id="c1", name="tool_a", arguments="{}"),
                Content.from_function_call(call_id="c2", name="tool_b", arguments="{}"),
                Content.from_function_call(call_id="c3", name="tool_c", arguments="{}"),
            ],
        ),
        Message(role="tool", contents=[Content.from_function_result(call_id="c1", result="result1")]),
        Message(role="tool", contents=[Content.from_function_result(call_id="c2", result="result2")]),
        Message(role="tool", contents=[Content.from_function_result(call_id="c3", result="result3")]),
    ]

    _, conversation = client._prepare_bedrock_messages(messages)

    assert len(conversation) == 2
    assert conversation[0]["role"] == "assistant"
    assert conversation[1]["role"] == "user"
    assert len(conversation[1]["content"]) == 3
    assert conversation[1]["content"][0]["toolResult"]["toolUseId"] == "c1"
    assert conversation[1]["content"][1]["toolResult"]["toolUseId"] == "c2"
    assert conversation[1]["content"][2]["toolResult"]["toolUseId"] == "c3"


def test_prepare_bedrock_messages_does_not_merge_unrelated_messages() -> None:
    """Tool results followed by another assistant message must not merge incorrectly."""
    client = _make_client()
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_function_call(call_id="c1", name="tool_a", arguments="{}"),
                Content.from_function_call(call_id="c2", name="tool_b", arguments="{}"),
            ],
        ),
        Message(role="tool", contents=[Content.from_function_result(call_id="c1", result="result1")]),
        Message(role="tool", contents=[Content.from_function_result(call_id="c2", result="result2")]),
        Message(role="assistant", contents=[Content.from_text(text="next response")]),
    ]

    _, conversation = client._prepare_bedrock_messages(messages)

    # Should have: assistant (toolUse), user (toolResult), assistant (text)
    assert len(conversation) == 3
    assert conversation[0]["role"] == "assistant"
    assert conversation[1]["role"] == "user"
    assert conversation[2]["role"] == "assistant"
    assert len(conversation[1]["content"]) == 2


def test_prepare_bedrock_messages_does_not_invent_missing_results() -> None:
    """Missing tool results must not be fabricated."""
    client = _make_client()
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_function_call(call_id="c1", name="tool_a", arguments="{}"),
                Content.from_function_call(call_id="c2", name="tool_b", arguments="{}"),
            ],
        ),
        Message(role="tool", contents=[Content.from_function_result(call_id="c1", result="result1")]),
        # c2 result is missing
    ]

    _, conversation = client._prepare_bedrock_messages(messages)

    assert len(conversation) == 2
    assert conversation[0]["role"] == "assistant"
    assert conversation[1]["role"] == "user"
    # Only c1 result should be present
    assert len(conversation[1]["content"]) == 1
    assert conversation[1]["content"][0]["toolResult"]["toolUseId"] == "c1"


def test_convert_content_to_bedrock_block_handles_errors_and_missing_items() -> None:
    """Function result conversion should serialize items, rich content warnings, and fallback results."""
    client = _make_client()
    diagnostic = "test-token-value at /srv/private/tool.py"
    rich_result = Content.from_function_result(
        call_id="call-1",
        result=[Content.from_text(text="summary"), Content.from_data(data=b"x", media_type="image/png")],
        exception=diagnostic,
    )
    restored_rich_result = Content.from_dict(rich_result.to_dict())
    fallback_result = Content.from_function_result(call_id="call-2", result={"answer": 42})
    fallback_result.items = None

    rich_block = client._convert_content_to_bedrock_block(restored_rich_result)
    fallback_block = client._convert_content_to_bedrock_block(fallback_result)

    assert rich_block == {
        "toolResult": {
            "toolUseId": "call-1",
            "content": [{"text": "summary"}],
            "status": "error",
        }
    }
    assert diagnostic not in str(rich_block)

    empty_diagnostic_block = client._convert_content_to_bedrock_block(
        Content.from_function_result(call_id="call-empty", result="failed", exception="")
    )
    assert empty_diagnostic_block is not None
    assert empty_diagnostic_block["toolResult"]["status"] == "error"

    assert fallback_block == {
        "toolResult": {
            "toolUseId": "call-2",
            "content": [{"json": {"answer": 42}}],
            "status": "success",
        }
    }
    assert client._convert_content_to_bedrock_block(Content.from_data(data=b"x", media_type="text/plain")) is None


def test_tool_result_helpers_cover_text_json_and_sequence_values() -> None:
    """Tool result helpers should normalize text, JSON, sequences, and custom objects."""
    client = _make_client()

    class _Serializable:
        def to_dict(self) -> dict[str, int]:
            return {"value": 1}

    assert client._convert_tool_result_to_blocks("plain text") == [{"text": "plain text"}]
    assert client._convert_prepared_tool_result_to_blocks([{"answer": 1}, "done"]) == [
        {"json": {"answer": 1}},
        {"text": "done"},
    ]
    assert client._convert_prepared_tool_result_to_blocks([]) == [{"text": ""}]
    assert client._normalize_tool_result_value(("a", 2)) == {"json": ["a", 2]}
    assert client._normalize_tool_result_value(Content.from_text(text="hello")) == {"text": "hello"}
    assert client._normalize_tool_result_value(_Serializable()) == {"json": {"value": 1}}


def test_prepare_tools_parse_message_contents_and_finish_reason_helpers() -> None:
    """Helper methods should ignore unsupported values and preserve Bedrock response semantics."""
    client = _make_client()
    mixed_tools = cast(
        list[FunctionTool | MutableMapping[str, Any]],
        [
            object(),
            {"toolSpec": {"name": "keep", "description": "desc", "inputSchema": {"json": {}}}},
        ],
    )

    prepared_tools = client._prepare_tools(mixed_tools)
    error_result = client._parse_message_contents([{"toolResult": {"status": "failure", "content": [{"text": "bad"}]}}])
    unsupported_result = client._parse_message_contents([{"image": "ignored"}])

    assert prepared_tools == {
        "tools": [{"toolSpec": {"name": "keep", "description": "desc", "inputSchema": {"json": {}}}}]
    }
    assert client._generate_tool_call_id().startswith("tool-call-")
    assert error_result[0].exception == "Bedrock tool result status: failure"
    assert error_result[0].result == "bad"
    assert unsupported_result == []
    assert client._map_finish_reason(None) is None
    assert client._convert_bedrock_tool_result_to_value(None) is None
    assert client._convert_bedrock_tool_result_to_value([{"text": "ok"}]) == "ok"
    assert client._convert_bedrock_tool_result_to_value([{"json": {"x": 1}}, 7]) == [{"x": 1}, 7]
    assert client._convert_bedrock_tool_result_to_value({"json": {"x": 1}}) == {"x": 1}
    assert client._convert_bedrock_tool_result_to_value({"text": "ok"}) == "ok"


def test_parse_message_contents_requires_tool_use_name() -> None:
    """Malformed toolUse blocks should raise a client response error."""
    from agent_framework.exceptions import ChatClientInvalidResponseException

    client = _make_client()

    with pytest.raises(ChatClientInvalidResponseException, match="missing required tool name"):
        client._parse_message_contents([{"toolUse": {"toolUseId": "call-1"}}])


def test_prepare_options_keeps_per_call_client_kwargs() -> None:
    """Per-call client kwargs must land in the Converse request, not vanish (#9344)."""
    client = _make_client()
    messages = [Message(role="user", contents=[Content.from_text(text="hello")])]

    request = client._prepare_options(
        messages,
        {},
        guardrailConfig={"guardrailIdentifier": "gr-1", "guardrailVersion": "DRAFT"},
        requestMetadata={"channel": "test"},
    )

    assert request["guardrailConfig"] == {"guardrailIdentifier": "gr-1", "guardrailVersion": "DRAFT"}
    assert request["requestMetadata"] == {"channel": "test"}


def test_prepare_options_prompt_cleanup_uses_overridden_model_id() -> None:
    """A prompt ARN arriving through client kwargs must trigger the ARN cleanup (#9344)."""
    client = _make_client()
    messages = [Message(role="user", contents=[Content.from_text(text="hello")])]

    request = client._prepare_options(
        messages,
        {},
        modelId="arn:aws:bedrock:us-east-1:123456789012:prompt/PROMPT123",
    )

    assert ":prompt/" in request["modelId"]
    assert "inferenceConfig" not in request, "prompt ARN requests must not carry inferenceConfig"
    assert "system" not in request
    assert "toolConfig" not in request


def _embedding_client_owning(runtime: Any) -> BedrockEmbeddingClient:
    """A client that owns the given runtime stub, so close() acts on the stub."""
    with patch("agent_framework_bedrock._embedding_client.Boto3Session") as session_cls:
        session_cls.return_value.client.return_value = runtime
        return BedrockEmbeddingClient(
            model="amazon.titan-embed-text-v2:0",
            region="us-east-1",
            access_key="access",
            secret_key="secret",
        )


@asynccontextmanager
async def _busy_default_executor() -> AsyncGenerator[threading.Event]:
    """Leave the loop's default executor with one worker and keep it busy.

    Work submitted to ``asyncio.to_thread`` is queued instead of run until the
    yielded event is set; the block itself waits for the worker to wind down.
    """
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    started = asyncio.Event()
    release = threading.Event()

    def occupy_worker() -> None:
        loop.call_soon_threadsafe(started.set)
        release.wait()

    blocker = loop.run_in_executor(None, occupy_worker)
    await started.wait()
    try:
        yield release
    finally:
        release.set()
        await blocker
        executor.shutdown(wait=True)


def _signal_to_thread(monkeypatch: pytest.MonkeyPatch, called: Callable[..., object] | None = None) -> asyncio.Event:
    """Report when ``asyncio.to_thread`` is first asked to run ``called``, which queues it before suspending.

    Every call counts when ``called`` is omitted.
    """
    reached = asyncio.Event()
    real_to_thread = asyncio.to_thread

    async def tracking_to_thread(func: Callable[..., object], /, *args: object, **kwargs: object) -> object:
        if called is None or func == called:
            reached.set()
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", tracking_to_thread)
    return reached


@pytest.mark.parametrize("injected", [False, True])
async def test_bedrock_embedding_client_context_ownership(injected: bool) -> None:
    """Context exit and close() release only the connector-owned runtime client."""
    runtime = MagicMock()
    client = (
        BedrockEmbeddingClient(model="amazon.titan-embed-text-v2:0", client=cast(BaseClient, runtime))
        if injected
        else _embedding_client_owning(runtime)
    )

    async with client as entered:
        assert entered is client
    await client.close()
    assert runtime.close.call_count == (0 if injected else 1)
    assert "_owns_client" not in client.to_dict()
    assert "_close_requested" not in client.to_dict()
    assert "_close_task" not in client.to_dict()
    assert "_sdk_calls" not in client.to_dict()


@pytest.mark.parametrize("injected", [False, True])
async def test_bedrock_embedding_client_rejects_reuse_only_after_owned_close(injected: bool) -> None:
    """An owned runtime client is unusable once close() was requested; an injected one stays with its caller."""
    runtime = MagicMock()
    runtime.invoke_model.return_value = {
        "body": BytesIO(json.dumps({"embedding": [0.1, 0.2], "inputTextTokenCount": 1}).encode())
    }
    client = (
        BedrockEmbeddingClient(model="amazon.titan-embed-text-v2:0", client=cast(BaseClient, runtime))
        if injected
        else _embedding_client_owning(runtime)
    )

    await client.close()
    await client.close()
    if injected:
        assert len(await client.get_embeddings(["still the caller's client"])) == 1
        runtime.close.assert_not_called()
    else:
        assert runtime.close.call_count == 1
        with pytest.raises(RuntimeError, match="is closed"):
            await client.get_embeddings(["after close"])
        runtime.invoke_model.assert_not_called()


async def test_bedrock_embedding_client_close_survives_a_cancelled_waiter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling the first caller must not drop a teardown still queued behind busy executor work."""
    runtime = MagicMock()
    client = _embedding_client_owning(runtime)
    reached_to_thread = _signal_to_thread(monkeypatch)

    async with _busy_default_executor() as release_worker:
        cancelled_waiter = asyncio.create_task(client.close())
        await reached_to_thread.wait()
        cancelled_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_waiter
        assert runtime.close.call_count == 0

        # A later close() waits for that same teardown instead of returning as if it had run.
        later_waiter = asyncio.create_task(client.close())
        for _ in range(10):
            await asyncio.sleep(0)
        assert not later_waiter.done()
        with pytest.raises(RuntimeError, match="is closed"):
            await client.get_embeddings(["after close"])

        release_worker.set()
        await later_waiter
    await client.close()
    assert runtime.close.call_count == 1


async def test_bedrock_embedding_client_close_reports_a_failed_teardown_to_every_caller() -> None:
    """A teardown that raised is raised again by the next close() rather than counted as done."""
    runtime = MagicMock()
    runtime.close.side_effect = RuntimeError("connection pools were not cleared")
    client = _embedding_client_owning(runtime)

    for _ in range(2):
        with pytest.raises(RuntimeError, match="connection pools were not cleared"):
            await client.close()
    assert runtime.close.call_count == 1


async def test_bedrock_embedding_client_close_reruns_a_teardown_cancelled_before_the_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A teardown task cancelled while still queued never reached the SDK, so the next close() carries it out."""
    runtime = MagicMock()
    client = _embedding_client_owning(runtime)
    reached_to_thread = _signal_to_thread(monkeypatch)

    async with _busy_default_executor() as release_worker:
        first_waiter = asyncio.create_task(client.close())
        await reached_to_thread.wait()
        teardown = client._close_task
        assert teardown is not None
        teardown.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.shield(teardown)
        with pytest.raises(asyncio.CancelledError):
            await first_waiter
        with pytest.raises(RuntimeError, match="is closed"):
            await client.get_embeddings(["after close"])

        release_worker.set()
        await client.close()
    assert runtime.close.call_count == 1


def _embedding_response() -> dict[str, Any]:
    return {"body": BytesIO(json.dumps({"embedding": [0.1, 0.2], "inputTextTokenCount": 1}).encode())}


class _SteeredEmbeddingRuntime:
    """A runtime stub that records the order of SDK calls; one input blocks until released.

    ``close`` stands in for clearing the connection pools: a call that returns after it
    has run leaves an open connection behind that nothing closes afterwards.
    """

    def __init__(self, *, blocking: str, failing: str | None = None) -> None:
        self.blocking = blocking
        self.failing = failing
        self.started = asyncio.Event()
        self.release = threading.Event()
        self.events: list[str] = []
        self.close_calls = 0
        self.meta = SimpleNamespace(endpoint_url="https://bedrock-runtime.test")
        self._loop = asyncio.get_running_loop()

    def invoke_model(self, **request: Any) -> dict[str, Any]:
        text = json.loads(request["body"])["inputText"]
        if text == self.failing:
            self.events.append("failed")
            raise RuntimeError("throttled")
        if text == self.blocking:
            self._loop.call_soon_threadsafe(self.started.set)
            self.release.wait(10)
        self.events.append("returned")
        return _embedding_response()

    def close(self) -> None:
        self.events.append("closed")
        self.close_calls += 1


async def test_bedrock_embedding_client_close_waits_for_the_sibling_of_a_failed_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sibling call that outlives a failed batch returns before the connection pools are cleared."""
    runtime = _SteeredEmbeddingRuntime(failing="fails", blocking="still running")
    client = _embedding_client_owning(runtime)
    reached_close = _signal_to_thread(monkeypatch, runtime.close)

    with pytest.raises(RuntimeError, match="throttled"):
        await client.get_embeddings(["fails", "still running"])
    await runtime.started.wait()
    try:
        closing = asyncio.create_task(client.close())
        for _ in range(10):
            await asyncio.sleep(0)
        # The sibling call is still in progress, so the teardown has not reached the SDK close.
        assert not reached_close.is_set()
        assert runtime.close_calls == 0
        with pytest.raises(RuntimeError, match="is closed"):
            await client.get_embeddings(["after close"])
    finally:
        runtime.release.set()
    await closing
    assert runtime.events == ["failed", "returned", "closed"]
    await client.close()
    assert runtime.close_calls == 1


async def test_bedrock_embedding_client_close_waits_for_a_call_left_by_a_cancelled_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call whose batch was cancelled keeps running in its thread; close() waits for that thread."""
    runtime = _SteeredEmbeddingRuntime(blocking="slow")
    client = _embedding_client_owning(runtime)
    reached_close = _signal_to_thread(monkeypatch, runtime.close)

    batch = asyncio.create_task(client.get_embeddings(["slow"]))
    await runtime.started.wait()
    try:
        batch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await batch

        closing = asyncio.create_task(client.close())
        for _ in range(10):
            await asyncio.sleep(0)
        assert not reached_close.is_set()
        assert runtime.close_calls == 0
    finally:
        runtime.release.set()
    await closing
    assert runtime.events == ["returned", "closed"]
    assert runtime.close_calls == 1


async def test_bedrock_embedding_client_rejects_batch_items_that_reach_the_sdk_after_close() -> None:
    """A batch item that has not reached the SDK when close() is requested fails instead of calling it."""
    runtime = MagicMock()
    runtime.invoke_model.side_effect = lambda **_: _embedding_response()
    client = _embedding_client_owning(runtime)

    batch = asyncio.create_task(client.get_embeddings(["first", "second"]))
    # Both tasks get one step before the batch items do: the batch passes its first check and
    # creates an item per value, then close() is requested, and only then the items run.
    closing = asyncio.create_task(client.close())

    with pytest.raises(RuntimeError, match="is closed"):
        await batch
    await closing
    runtime.invoke_model.assert_not_called()
    assert runtime.close.call_count == 1
