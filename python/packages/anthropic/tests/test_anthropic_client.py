# Copyright (c) Microsoft. All rights reserved.
import asyncio
import json
import logging
import os
import re
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, cast
from unittest.mock import MagicMock, patch

import anthropic as anthropic_sdk
import httpx2
import pytest
from agent_framework import (
    Agent,
    ChatMiddlewareLayer,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    FileHistoryProvider,
    FunctionInvocationLayer,
    FunctionTool,
    InlineSkill,
    Message,
    ResponseInvalidatedException,
    ResponseStream,
    SkillFrontmatter,
    SkillsProvider,
    SupportsChatGetResponse,
    tool,
)
from agent_framework._settings import SecretString, load_settings
from agent_framework._tools import SHELL_TOOL_KIND_VALUE
from agent_framework.exceptions import (
    ChatClientException,
    ChatClientInvalidAuthException,
    ChatClientInvalidRequestException,
    ContentError,
)
from agent_framework.observability import ChatTelemetryLayer
from anthropic.types.beta import (
    BetaCitationCharLocation,
    BetaCitationsDelta,
    BetaCitationsWebSearchResultLocation,
    BetaMessage,
    BetaMessageDeltaUsage,
    BetaRawContentBlockDeltaEvent,
    BetaRawContentBlockStartEvent,
    BetaRawMessageStreamEvent,
    BetaRedactedThinkingBlock,
    BetaServerToolUseBlock,
    BetaTextBlock,
    BetaTextDelta,
    BetaThinkingBlock,
    BetaToolUseBlock,
    BetaUsage,
    BetaWebSearchResultBlock,
    BetaWebSearchToolResultBlock,
)
from pydantic import BaseModel, ConfigDict, Field

from agent_framework_anthropic import AnthropicChatOptions, AnthropicClient, RawAnthropicClient
from agent_framework_anthropic._chat_client import AnthropicSettings, _AnthropicRequestState
from agent_framework_anthropic._feature_usage import FeatureIndex

# Test constants
VALID_PNG_BASE64 = b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="

skip_if_anthropic_integration_tests_disabled = pytest.mark.skipif(
    os.getenv("ANTHROPIC_API_KEY", "") in ("", "test-api-key-12345"),
    reason="No real ANTHROPIC_API_KEY provided; skipping integration tests.",
)


def create_test_anthropic_client(
    mock_anthropic_client: MagicMock,
    model: str | None = None,
    anthropic_settings: AnthropicSettings | None = None,
) -> AnthropicClient:
    """Helper function to create AnthropicClient instances for testing, bypassing normal validation."""
    from agent_framework._tools import normalize_function_invocation_configuration

    if anthropic_settings is None:
        anthropic_settings = load_settings(
            AnthropicSettings,
            env_prefix="ANTHROPIC_",
            api_key="test-api-key-12345",
            chat_model="claude-3-5-sonnet-20241022",
        )

    # Create client instance directly
    client = object.__new__(AnthropicClient)

    # Set attributes directly
    client.anthropic_client = mock_anthropic_client
    client.model = model or anthropic_settings["chat_model"]
    client.additional_properties = {}
    cast(Any, client).middleware = None
    client.additional_beta_flags = []
    client.chat_middleware = []
    client.function_middleware = []
    client._cached_chat_middleware_pipeline = None
    client._cached_function_middleware_pipeline = None
    client.function_invocation_configuration = normalize_function_invocation_configuration(None)

    return client


# Settings Tests


def test_anthropic_settings_init(anthropic_unit_test_env: dict[str, str]) -> None:
    """Test AnthropicSettings initialization."""
    settings = load_settings(AnthropicSettings, env_prefix="ANTHROPIC_")

    assert settings["api_key"] is not None
    assert settings["api_key"].get_secret_value() == anthropic_unit_test_env["ANTHROPIC_API_KEY"]
    assert settings["chat_model"] == anthropic_unit_test_env["ANTHROPIC_CHAT_MODEL"]


@pytest.mark.parametrize("api_key", ["custom-api-key", SecretString("custom-api-key")], ids=["str", "secret"])
def test_anthropic_settings_init_with_explicit_values(api_key: str | SecretString) -> None:
    """Test AnthropicSettings initialization with explicit values."""
    settings = load_settings(
        AnthropicSettings,
        env_prefix="ANTHROPIC_",
        api_key=api_key,
        chat_model="claude-3-opus-20240229",
    )

    assert isinstance(settings["api_key"], SecretString)
    assert settings["api_key"].get_secret_value() == "custom-api-key"
    assert "custom-api-key" not in str(settings["api_key"])
    assert "custom-api-key" not in repr(settings)
    assert settings["chat_model"] == "claude-3-opus-20240229"


@pytest.mark.parametrize("exclude_list", [["ANTHROPIC_API_KEY"]], indirect=True)
def test_anthropic_settings_missing_api_key(
    anthropic_unit_test_env: dict[str, str],
) -> None:
    """Test AnthropicSettings when API key is missing."""
    settings = load_settings(AnthropicSettings, env_prefix="ANTHROPIC_")
    assert settings["api_key"] is None
    assert settings["chat_model"] == anthropic_unit_test_env["ANTHROPIC_CHAT_MODEL"]


# Client Initialization Tests


def test_anthropic_client_init_with_client(mock_anthropic_client: MagicMock) -> None:
    """Test AnthropicClient initialization with existing anthropic_client."""
    client = create_test_anthropic_client(mock_anthropic_client, model="claude-3-5-sonnet-20241022")

    assert client.anthropic_client is mock_anthropic_client
    assert client.model == "claude-3-5-sonnet-20241022"
    assert isinstance(client, SupportsChatGetResponse)


def test_anthropic_client_wraps_raw_client_with_standard_layer_order() -> None:
    """Test AnthropicClient composes the standard public layer stack around the raw client."""
    assert issubclass(AnthropicClient, RawAnthropicClient)
    mro = AnthropicClient.__mro__
    assert mro.index(FunctionInvocationLayer) < mro.index(ChatMiddlewareLayer)
    assert mro.index(ChatMiddlewareLayer) < mro.index(ChatTelemetryLayer)
    assert mro.index(ChatTelemetryLayer) < mro.index(RawAnthropicClient)
    # RawAnthropicClient must not include the convenience layers
    assert not issubclass(RawAnthropicClient, FunctionInvocationLayer)
    assert not issubclass(RawAnthropicClient, ChatMiddlewareLayer)
    assert not issubclass(RawAnthropicClient, ChatTelemetryLayer)


def test_agent_accepts_anthropic_clients() -> None:
    raw_client = RawAnthropicClient(api_key="test-api-key", model="claude-3-5-sonnet-20241022")
    raw_agent = Agent(client=raw_client, instructions="test agent")
    assert raw_agent.client is raw_client

    client = AnthropicClient(api_key="test-api-key", model="claude-3-5-sonnet-20241022")
    agent = Agent(client=client, instructions="test agent")
    assert agent.client is client


@pytest.mark.parametrize("secret_type", [str, SecretString], ids=["str", "secret"])
def test_anthropic_client_init_auto_create_client(
    anthropic_unit_test_env: dict[str, str],
    secret_type: type[str] | type[SecretString],
) -> None:
    """Test AnthropicClient initialization with auto-created anthropic_client."""
    client = AnthropicClient(
        api_key=secret_type(anthropic_unit_test_env["ANTHROPIC_API_KEY"]),
        model=anthropic_unit_test_env["ANTHROPIC_CHAT_MODEL"],
    )

    anthropic_client = client.anthropic_client
    assert isinstance(anthropic_client, anthropic_sdk.AsyncAnthropic)
    assert type(anthropic_client.api_key) is str
    assert anthropic_client.api_key == anthropic_unit_test_env["ANTHROPIC_API_KEY"]
    assert client.model == anthropic_unit_test_env["ANTHROPIC_CHAT_MODEL"]


def test_anthropic_client_init_with_base_url(
    anthropic_unit_test_env: dict[str, str],
) -> None:
    """Test AnthropicClient accepts a base_url and passes it to the underlying AsyncAnthropic client."""
    custom_url = "https://custom-anthropic-endpoint.com"
    client = AnthropicClient(
        api_key=anthropic_unit_test_env["ANTHROPIC_API_KEY"],
        model=anthropic_unit_test_env["ANTHROPIC_CHAT_MODEL"],
        base_url=custom_url,
    )

    assert custom_url in str(client.anthropic_client.base_url)


def test_raw_anthropic_client_init_with_base_url(
    anthropic_unit_test_env: dict[str, str],
) -> None:
    """Test RawAnthropicClient accepts a base_url and passes it to the underlying AsyncAnthropic client."""
    custom_url = "https://custom-anthropic-endpoint.com"
    client = RawAnthropicClient(
        api_key=anthropic_unit_test_env["ANTHROPIC_API_KEY"],
        model=anthropic_unit_test_env["ANTHROPIC_CHAT_MODEL"],
        base_url=custom_url,
    )

    assert custom_url in str(client.anthropic_client.base_url)


@pytest.mark.parametrize(
    "override_env_param_dict",
    [{"ANTHROPIC_BASE_URL": "https://env-base-url.example.com"}],
    indirect=True,
)
def test_anthropic_client_init_base_url_from_env(
    anthropic_unit_test_env: dict[str, str],
) -> None:
    """Test AnthropicClient picks up base_url from ANTHROPIC_BASE_URL env variable when not passed explicitly."""
    client = AnthropicClient(
        api_key=anthropic_unit_test_env["ANTHROPIC_API_KEY"],
        model=anthropic_unit_test_env["ANTHROPIC_CHAT_MODEL"],
    )

    assert anthropic_unit_test_env["ANTHROPIC_BASE_URL"] in str(client.anthropic_client.base_url)


@pytest.mark.parametrize(
    "override_env_param_dict",
    [{"ANTHROPIC_BASE_URL": "https://env-base-url.example.com"}],
    indirect=True,
)
def test_raw_anthropic_client_init_base_url_from_env(
    anthropic_unit_test_env: dict[str, str],
) -> None:
    """Test RawAnthropicClient picks up base_url from ANTHROPIC_BASE_URL env variable when not passed explicitly."""
    client = RawAnthropicClient(
        api_key=anthropic_unit_test_env["ANTHROPIC_API_KEY"],
        model=anthropic_unit_test_env["ANTHROPIC_CHAT_MODEL"],
    )

    assert anthropic_unit_test_env["ANTHROPIC_BASE_URL"] in str(client.anthropic_client.base_url)


@pytest.mark.parametrize(
    "override_env_param_dict",
    [{"ANTHROPIC_BASE_URL": "https://env-base-url.example.com"}],
    indirect=True,
)
def test_anthropic_client_init_explicit_base_url_wins_over_env(
    anthropic_unit_test_env: dict[str, str],
) -> None:
    """Test that an explicit base_url kwarg takes priority over ANTHROPIC_BASE_URL env variable."""
    explicit_url = "https://explicit-endpoint.example.com"
    client = AnthropicClient(
        api_key=anthropic_unit_test_env["ANTHROPIC_API_KEY"],
        model=anthropic_unit_test_env["ANTHROPIC_CHAT_MODEL"],
        base_url=explicit_url,
    )

    assert explicit_url in str(client.anthropic_client.base_url)
    assert anthropic_unit_test_env["ANTHROPIC_BASE_URL"] not in str(client.anthropic_client.base_url)


@pytest.mark.parametrize(
    "override_env_param_dict",
    [{"ANTHROPIC_BASE_URL": "https://env-base-url.example.com"}],
    indirect=True,
)
def test_raw_anthropic_client_init_explicit_base_url_wins_over_env(
    anthropic_unit_test_env: dict[str, str],
) -> None:
    """Test that an explicit base_url kwarg takes priority over ANTHROPIC_BASE_URL env variable."""
    explicit_url = "https://explicit-endpoint.example.com"
    client = RawAnthropicClient(
        api_key=anthropic_unit_test_env["ANTHROPIC_API_KEY"],
        model=anthropic_unit_test_env["ANTHROPIC_CHAT_MODEL"],
        base_url=explicit_url,
    )

    assert explicit_url in str(client.anthropic_client.base_url)
    assert anthropic_unit_test_env["ANTHROPIC_BASE_URL"] not in str(client.anthropic_client.base_url)


def test_anthropic_client_init_missing_api_key() -> None:
    """Test AnthropicClient initialization when API key is missing."""
    with patch("agent_framework_anthropic._chat_client.load_settings") as mock_load:
        mock_load.return_value = {
            "api_key": None,
            "chat_model": "claude-3-5-sonnet-20241022",
        }

        with pytest.raises(ValueError, match="Anthropic API key is required"):
            AnthropicClient()


def test_anthropic_client_service_url(mock_anthropic_client: MagicMock) -> None:
    """Test service_url method."""
    client = create_test_anthropic_client(mock_anthropic_client)
    assert client.service_url() == "https://api.anthropic.com"


# Message Conversion Tests


def test_prepare_message_for_anthropic_text(mock_anthropic_client: MagicMock) -> None:
    """Test converting text message to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(role="user", contents=["Hello, world!"])

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "user"
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "text"
    assert result["content"][0]["text"] == "Hello, world!"


def test_prepare_message_for_anthropic_function_call(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting function call message to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[
            Content.from_function_call(
                call_id="call_123",
                name="get_weather",
                arguments={"location": "San Francisco"},
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "assistant"
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "tool_use"
    assert result["content"][0]["id"] == "call_123"
    assert result["content"][0]["name"] == "get_weather"
    assert result["content"][0]["input"] == {"location": "San Francisco"}


def test_prepare_message_for_anthropic_server_tool_call(
    mock_anthropic_client: MagicMock,
) -> None:
    """Hosted Anthropic calls must replay as server_tool_use blocks."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[
            Content.from_function_call(
                call_id="srvtoolu_123",
                name="web_search",
                arguments={"query": "Agent Framework"},
                informational_only=True,
                hosted=True,
                additional_properties={
                    "anthropic": {
                        "server_tool_block": {
                            "type": "server_tool_use",
                            "caller": {"type": "direct"},
                        }
                    }
                },
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result == {
        "role": "assistant",
        "content": [
            {
                "type": "server_tool_use",
                "id": "srvtoolu_123",
                "name": "web_search",
                "input": {"query": "Agent Framework"},
                "caller": {"type": "direct"},
            }
        ],
    }


def test_prepare_message_for_anthropic_legacy_server_tool_call_uses_id_prefix(
    mock_anthropic_client: MagicMock,
) -> None:
    """Legacy history can recover server_tool_use from Anthropic's reserved ID prefix."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[
            Content.from_function_call(
                call_id="srvtoolu_legacy",
                name="web_search",
                arguments={"query": "Agent Framework"},
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["content"] == [
        {
            "type": "server_tool_use",
            "id": "srvtoolu_legacy",
            "name": "web_search",
            "input": {"query": "Agent Framework"},
        }
    ]


def test_prepare_message_for_anthropic_does_not_infer_server_tool_from_hosted(
    mock_anthropic_client: MagicMock,
) -> None:
    """Provider-neutral hosted calls remain ordinary tool_use without Anthropic provenance."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[
            Content.from_function_call(
                call_id="hosted-call",
                name="external_hosted_tool",
                arguments={"value": "test"},
                informational_only=True,
                hosted=True,
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["content"] == [
        {
            "type": "tool_use",
            "id": "hosted-call",
            "name": "external_hosted_tool",
            "input": {"value": "test"},
        }
    ]


def test_prepare_message_for_anthropic_function_result(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting function result message to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="tool",
        contents=[
            Content.from_function_result(
                call_id="call_123",
                result="Sunny, 72°F",
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "user"
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "tool_result"
    assert result["content"][0]["tool_use_id"] == "call_123"
    tool_content = result["content"][0]["content"]
    assert isinstance(tool_content, list)
    assert len(tool_content) == 1
    assert tool_content[0]["type"] == "text"
    assert "Sunny" in tool_content[0]["text"]
    assert "72" in tool_content[0]["text"]
    assert result["content"][0]["is_error"] is False


def test_prepare_message_for_anthropic_rejects_unrecoverable_legacy_server_tool_result(
    mock_anthropic_client: MagicMock,
) -> None:
    """Legacy server results without structured provider metadata must fail before the request."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[Content.from_function_result(call_id="srvtoolu_legacy", result="lost structured result")],
    )

    with pytest.raises(ContentError, match="provider metadata is missing"):
        client._prepare_message_for_anthropic(message)


def test_prepare_message_for_anthropic_preserves_redacted_error_status(
    mock_anthropic_client: MagicMock,
) -> None:
    """Persisted tool failures retain error status without exposing diagnostics."""
    client = create_test_anthropic_client(mock_anthropic_client)
    diagnostic = "test-token-value at /srv/private/tool.py"
    failed_result = Content.from_function_result(
        call_id="call_123",
        result="Error: Function failed.",
        exception=diagnostic,
    )
    restored_result = Content.from_dict(failed_result.to_dict())
    message = Message(role="tool", contents=[restored_result])

    result = client._prepare_message_for_anthropic(message)

    tool_result = result["content"][0]
    assert tool_result["type"] == "tool_result"
    assert tool_result["is_error"] is True
    assert diagnostic not in str(tool_result)
    tool_content = tool_result["content"]
    assert isinstance(tool_content, list)
    assert tool_content[0]["text"] == "Error: Function failed."


def test_prepare_message_for_anthropic_function_result_with_data_image(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test function result with a data-type image item produces a base64 image block."""
    client = create_test_anthropic_client(mock_anthropic_client)
    image_content = Content.from_data(data=b"fake_image_bytes", media_type="image/png")
    message = Message(
        role="tool",
        contents=[
            Content.from_function_result(
                call_id="call_img",
                result=[Content.from_text("Here is the image"), image_content],
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "user"
    tool_result = result["content"][0]
    assert tool_result["type"] == "tool_result"
    assert tool_result["tool_use_id"] == "call_img"
    content = tool_result["content"]
    assert len(content) == 2
    assert content[0]["type"] == "text"
    assert content[0]["text"] == "Here is the image"
    assert content[1]["type"] == "image"
    assert content[1]["source"]["type"] == "base64"
    assert content[1]["source"]["media_type"] == "image/png"


def test_prepare_message_for_anthropic_function_result_with_uri_image(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test function result with a uri-type image item produces a URL image block."""
    client = create_test_anthropic_client(mock_anthropic_client)
    uri_content = Content.from_uri(uri="https://example.com/image.png", media_type="image/png")
    message = Message(
        role="tool",
        contents=[
            Content.from_function_result(
                call_id="call_uri",
                result=[uri_content],
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    tool_result = result["content"][0]
    content = tool_result["content"]
    assert len(content) == 1
    assert content[0]["type"] == "image"
    assert content[0]["source"]["type"] == "url"
    assert content[0]["source"]["url"] == "https://example.com/image.png"


def test_prepare_message_for_anthropic_function_result_with_unsupported_media(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test function result with unsupported media type skips the item."""
    client = create_test_anthropic_client(mock_anthropic_client)
    audio_content = Content.from_data(data=b"audio_bytes", media_type="audio/wav")
    message = Message(
        role="tool",
        contents=[
            Content.from_function_result(
                call_id="call_audio",
                result=[Content.from_text("Some text"), audio_content],
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    tool_result = result["content"][0]
    content = tool_result["content"]
    # Audio should be skipped, only text remains
    assert len(content) == 1
    assert content[0]["type"] == "text"
    assert content[0]["text"] == "Some text"


def test_prepare_message_for_anthropic_function_result_all_unsupported_media(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test function result where all items are unsupported falls back to string result."""
    client = create_test_anthropic_client(mock_anthropic_client)
    audio_content = Content.from_data(data=b"audio_bytes", media_type="audio/wav")
    message = Message(
        role="tool",
        contents=[
            Content.from_function_result(
                call_id="call_all_unsupported",
                result=[audio_content],
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    tool_result = result["content"][0]
    # All items unsupported → tool_content is empty → falls back to string result
    assert tool_result["content"] == ""


def test_prepare_message_for_anthropic_text_reasoning(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting text reasoning message to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[Content.from_text_reasoning(text="Let me think about this...")],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "assistant"
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "thinking"
    assert result["content"][0]["thinking"] == "Let me think about this..."
    assert "signature" not in result["content"][0]


def test_prepare_message_for_anthropic_text_reasoning_with_signature(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting text reasoning message with signature to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[Content.from_text_reasoning(text="Let me think about this...", protected_data="sig_abc123")],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "assistant"
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "thinking"
    assert result["content"][0]["thinking"] == "Let me think about this..."
    assert result["content"][0]["signature"] == "sig_abc123"


def test_prepare_message_for_anthropic_unsigned_native_thinking_is_thinking(
    mock_anthropic_client: MagicMock,
) -> None:
    """An unsigned Anthropic thinking block still replays as thinking, not as text.

    Parsed thinking items carry a generated Content.id, which is also used for
    provider reasoning summaries. The native block marker keeps the two apart.
    """
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=client._parse_contents_from_anthropic([
            BetaThinkingBlock(type="thinking", thinking="Visible summary.", signature="")
        ]),
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["content"] == [{"type": "thinking", "thinking": "Visible summary."}]


def test_prepare_message_for_anthropic_provider_reasoning_without_signature_is_text(
    mock_anthropic_client: MagicMock,
) -> None:
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[Content.from_text_reasoning(id="rs_abc123", text="Foundry summary")],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["content"] == [{"type": "text", "text": "Foundry summary"}]


def test_prepare_message_for_anthropic_attaches_signature_only_reasoning(
    mock_anthropic_client: MagicMock,
) -> None:
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[
            Content.from_text_reasoning(text="Let me think about this..."),
            Content.from_text_reasoning(text=None, protected_data="sig_abc123"),
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["content"] == [
        {"type": "thinking", "thinking": "Let me think about this...", "signature": "sig_abc123"}
    ]


def test_prepare_message_for_anthropic_empty_signed_thinking_is_replayed(
    mock_anthropic_client: MagicMock,
) -> None:
    """Empty signed thinking blocks must serialize as thinking, not be skipped.

    Anthropic requires thinking blocks (including empty thinking text) to be
    replayed unchanged before tool results. See microsoft/agent-framework#8168.
    """
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[
            Content.from_text_reasoning(text="", protected_data="synthetic-signature"),
            Content.from_function_call(
                call_id="toolu_test",
                name="lookup",
                arguments={},
            ),
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["content"][0] == {
        "type": "thinking",
        "thinking": "",
        "signature": "synthetic-signature",
    }
    assert result["content"][1]["type"] == "tool_use"
    assert result["content"][1]["id"] == "toolu_test"


def test_prepare_message_for_anthropic_redacted_thinking_with_tool_use(
    mock_anthropic_client: MagicMock,
) -> None:
    """Redacted reasoning round-trips unchanged before a tool call.

    Anthropic requires the thinking blocks of the last assistant turn, including
    ``redacted_thinking``, to be replayed unmodified while tool use continues.
    """
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=client._parse_contents_from_anthropic([
            BetaRedactedThinkingBlock(type="redacted_thinking", data="synthetic-opaque-data"),
            BetaToolUseBlock(type="tool_use", id="toolu_test", name="lookup", input={}),
        ]),
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["content"] == [
        {"type": "redacted_thinking", "data": "synthetic-opaque-data"},
        {"type": "tool_use", "id": "toolu_test", "name": "lookup", "input": {}},
    ]


def test_parse_then_replay_anthropic_redacted_thinking_preserves_payload(
    mock_anthropic_client: MagicMock,
) -> None:
    """Persisted history replays redacted reasoning without its raw SDK representation."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=client._parse_contents_from_anthropic([
            BetaRedactedThinkingBlock(type="redacted_thinking", data="synthetic-opaque-data"),
            BetaToolUseBlock(type="tool_use", id="toolu_test", name="lookup", input={}),
        ]),
    )

    restored = Message.from_dict(message.to_dict())
    prepared = client._prepare_message_for_anthropic(restored)

    assert prepared["content"] == [
        {"type": "redacted_thinking", "data": "synthetic-opaque-data"},
        {"type": "tool_use", "id": "toolu_test", "name": "lookup", "input": {}},
    ]


def test_prepare_message_for_anthropic_thinking_then_redacted_thinking_with_tool_use(
    mock_anthropic_client: MagicMock,
) -> None:
    """A normal thinking block and a redacted thinking block stay separate blocks."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=client._parse_contents_from_anthropic([
            BetaThinkingBlock(type="thinking", thinking="Visible summary.", signature="synthetic-signature"),
            BetaRedactedThinkingBlock(type="redacted_thinking", data="synthetic-opaque-data"),
            BetaToolUseBlock(type="tool_use", id="toolu_test", name="lookup", input={}),
        ]),
    )

    result = client._prepare_message_for_anthropic(message)

    assert [block["type"] for block in result["content"]] == ["thinking", "redacted_thinking", "tool_use"]
    assert result["content"][0] == {
        "type": "thinking",
        "thinking": "Visible summary.",
        "signature": "synthetic-signature",
    }
    assert result["content"][1] == {"type": "redacted_thinking", "data": "synthetic-opaque-data"}


def test_prepare_message_for_anthropic_redacted_thinking_without_payload_raises(
    mock_anthropic_client: MagicMock,
) -> None:
    """A marked redacted reasoning item without its opaque payload fails loudly instead of vanishing."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[
            Content.from_text_reasoning(
                id="reasoning-test",
                additional_properties={"anthropic": {"reasoning_block": "redacted_thinking"}},
            ),
            Content.from_function_call(call_id="toolu_test", name="lookup", arguments={}),
        ],
    )

    with pytest.raises(ContentError, match="redacted thinking"):
        client._prepare_message_for_anthropic(message)


def test_streaming_replay_preserves_redacted_thinking_block(
    mock_anthropic_client: MagicMock,
) -> None:
    """Streamed redacted reasoning stays its own reasoning item and is replayed before tool_use.

    Offline synthetic SDK events — no network. Regression for microsoft/agent-framework#10104.
    """
    client = create_test_anthropic_client(mock_anthropic_client)

    events: list[BetaRawMessageStreamEvent] = [
        BetaRawContentBlockStartEvent.model_validate({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": "Visible summary.", "signature": ""},
        }),
        BetaRawContentBlockDeltaEvent.model_validate({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "synthetic-signature"},
        }),
        BetaRawContentBlockStartEvent.model_validate({
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "redacted_thinking", "data": "synthetic-opaque-data"},
        }),
        BetaRawContentBlockStartEvent.model_validate({
            "type": "content_block_start",
            "index": 2,
            "content_block": {"type": "tool_use", "id": "toolu_test", "name": "lookup", "input": {}},
        }),
    ]

    updates = [client._process_stream_event(event) for event in events]
    response = ChatResponse.from_updates([update for update in updates if update is not None])
    message = response.messages[0]
    reasoning = [content for content in message.contents if content.type == "text_reasoning"]
    assert len(reasoning) == 2

    prepared = client._prepare_message_for_anthropic(message)
    assert [block["type"] for block in prepared["content"]] == ["thinking", "redacted_thinking", "tool_use"]
    assert prepared["content"][0]["signature"] == "synthetic-signature"
    assert prepared["content"][1]["data"] == "synthetic-opaque-data"


def test_streaming_replay_preserves_only_redacted_thinking_block(
    mock_anthropic_client: MagicMock,
) -> None:
    """A streamed response containing only a redacted thinking block still replays it."""
    client = create_test_anthropic_client(mock_anthropic_client)

    events: list[BetaRawMessageStreamEvent] = [
        BetaRawContentBlockStartEvent.model_validate({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "redacted_thinking", "data": "synthetic-opaque-data"},
        }),
        BetaRawContentBlockStartEvent.model_validate({
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "toolu_test", "name": "lookup", "input": {}},
        }),
    ]

    updates = [client._process_stream_event(event) for event in events]
    response = ChatResponse.from_updates([update for update in updates if update is not None])

    prepared = client._prepare_message_for_anthropic(response.messages[0])
    assert prepared["content"] == [
        {"type": "redacted_thinking", "data": "synthetic-opaque-data"},
        {"type": "tool_use", "id": "toolu_test", "name": "lookup", "input": {}},
    ]


def test_streaming_replay_preserves_empty_signed_thinking_block(
    mock_anthropic_client: MagicMock,
) -> None:
    """Stream empty thinking + signature_delta + tool_use, then replay via from_updates.

    Offline synthetic SDK events — no network. Regression for #8168.
    """
    from anthropic.types.beta import (
        BetaRawContentBlockDeltaEvent,
        BetaRawContentBlockStartEvent,
        BetaRawMessageStreamEvent,
    )

    client = create_test_anthropic_client(mock_anthropic_client)

    events: list[BetaRawMessageStreamEvent] = [
        BetaRawContentBlockStartEvent.model_validate({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": "", "signature": ""},
        }),
        BetaRawContentBlockDeltaEvent.model_validate({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "synthetic-signature"},
        }),
        BetaRawContentBlockStartEvent.model_validate({
            "type": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_test",
                "name": "lookup",
                "input": {},
            },
        }),
    ]

    updates = [client._process_stream_event(event) for event in events]
    response = ChatResponse.from_updates([u for u in updates if u is not None])
    message = response.messages[0]
    reasoning = next(c for c in message.contents if c.type == "text_reasoning")
    assert reasoning.text == ""
    assert reasoning.protected_data == "synthetic-signature"

    prepared = client._prepare_message_for_anthropic(message)
    assert prepared["content"][0]["type"] == "thinking"
    assert prepared["content"][0]["thinking"] == ""
    assert prepared["content"][0]["signature"] == "synthetic-signature"
    assert prepared["content"][1]["type"] == "tool_use"


def test_prepare_message_for_anthropic_skips_orphan_signature_only_reasoning(
    mock_anthropic_client: MagicMock,
) -> None:
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[
            Content.from_text_reasoning(text=None, protected_data="sig_abc123"),
            Content.from_function_call(
                call_id="call_123",
                name="get_weather",
                arguments={"location": "San Francisco"},
            ),
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "tool_use"
    assert result["content"][0]["id"] == "call_123"


def test_prepare_message_for_anthropic_mcp_server_tool_call(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting MCP server tool call message to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[
            Content.from_mcp_server_tool_call(
                call_id="mcp_call_123",
                tool_name="search_docs",
                server_name="microsoft-learn",
                arguments={"query": "Azure Functions"},
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "assistant"
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "mcp_tool_use"
    assert result["content"][0]["id"] == "mcp_call_123"
    assert result["content"][0]["name"] == "search_docs"
    assert result["content"][0]["server_name"] == "microsoft-learn"
    assert result["content"][0]["input"] == {"query": "Azure Functions"}


def test_prepare_message_for_anthropic_mcp_server_tool_call_no_server_name(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting MCP server tool call with no server name defaults to empty string."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="assistant",
        contents=[
            Content.from_mcp_server_tool_call(
                call_id="mcp_call_456",
                tool_name="list_files",
                arguments=None,
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "assistant"
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "mcp_tool_use"
    assert result["content"][0]["id"] == "mcp_call_456"
    assert result["content"][0]["name"] == "list_files"
    assert result["content"][0]["server_name"] == ""
    assert result["content"][0]["input"] == {}


def test_prepare_message_for_anthropic_mcp_server_tool_result(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting MCP server tool result message to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="tool",
        contents=[
            Content.from_mcp_server_tool_result(
                call_id="mcp_call_123",
                output="Found 3 results for Azure Functions.",
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "user"
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "mcp_tool_result"
    assert result["content"][0]["tool_use_id"] == "mcp_call_123"
    assert result["content"][0]["content"] == "Found 3 results for Azure Functions."


def test_prepare_message_for_anthropic_mcp_server_tool_result_none_output(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting MCP server tool result with None output defaults to empty string."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="tool",
        contents=[
            Content.from_mcp_server_tool_result(
                call_id="mcp_call_789",
                output=None,
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "user"
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "mcp_tool_result"
    assert result["content"][0]["tool_use_id"] == "mcp_call_789"
    assert result["content"][0]["content"] == ""


def test_prepare_message_for_anthropic_mcp_server_tool_result_content_list(
    mock_anthropic_client: MagicMock,
) -> None:
    """List-based MCP results must replay as text blocks, not Content objects."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="tool",
        contents=[
            Content.from_mcp_server_tool_result(
                call_id="mcp_call_list",
                output=[
                    Content.from_text("Found 3 results."),
                    {"type": "text", "text": "Second block."},
                    Content.from_uri("https://example.com/a.png", media_type="image/png"),
                ],
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "user"
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "mcp_tool_result"
    assert result["content"][0]["content"] == [
        {"type": "text", "text": "Found 3 results."},
        {"type": "text", "text": "Second block."},
    ]
    # The request body must remain JSON serializable.
    json.dumps(result)


def test_prepare_message_for_anthropic_mcp_server_tool_result_top_level_text_mapping(
    mock_anthropic_client: MagicMock,
) -> None:
    """A top-level text-block mapping must replay as a text block, not a Python repr."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="tool",
        contents=[
            Content.from_mcp_server_tool_result(
                call_id="mcp_call_top_level",
                output={"type": "text", "text": "top-level"},
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["content"][0]["content"] == [{"type": "text", "text": "top-level"}]
    json.dumps(result)


def test_prepare_message_for_anthropic_mcp_server_tool_result_top_level_non_text_mapping(
    mock_anthropic_client: MagicMock,
) -> None:
    """A non-dict Mapping must be JSON-encoded rather than stringified as a Python repr."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="tool",
        contents=[
            Content.from_mcp_server_tool_result(
                call_id="mcp_call_json",
                output=MappingProxyType({"result": "ok", "count": 2}),
            )
        ],
    )

    result = client._prepare_message_for_anthropic(message)

    assert json.loads(result["content"][0]["content"]) == {"result": "ok", "count": 2}
    json.dumps(result)


def test_parse_then_replay_anthropic_mcp_tool_result_list_content(
    mock_anthropic_client: MagicMock,
) -> None:
    """A parsed list-content MCP result must be replayed as serializable text blocks."""
    client = create_test_anthropic_client(mock_anthropic_client)

    mock_text_block = MagicMock()
    mock_text_block.type = "text"
    mock_text_block.text = "Result text"

    mock_block = MagicMock()
    mock_block.type = "mcp_tool_result"
    mock_block.tool_use_id = "call_123"
    mock_block.content = [mock_text_block]

    parsed = client._parse_contents_from_anthropic([mock_block])
    result = client._prepare_message_for_anthropic(Message(role="tool", contents=parsed))

    assert result["content"][0]["type"] == "mcp_tool_result"
    assert result["content"][0]["content"] == [{"type": "text", "text": "Result text"}]
    json.dumps(result)


def test_prepare_message_for_anthropic_mcp_server_tool_result_after_round_trip(
    mock_anthropic_client: MagicMock,
) -> None:
    """Persisted MCP results must replay after Content.from_dict rebuilds nested Content."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="tool",
        contents=[
            Content.from_mcp_server_tool_result(
                call_id="mcp_call_roundtrip",
                output=[Content.from_text("round-trip output")],
            )
        ],
    )
    restored = Message.from_dict(message.to_dict())

    result = client._prepare_message_for_anthropic(restored)

    assert result["content"][0]["type"] == "mcp_tool_result"
    assert result["content"][0]["content"] == [{"type": "text", "text": "round-trip output"}]
    json.dumps(result)


def _mcp_tool_result_block(*, is_error: bool | None, text: str = "Result text") -> MagicMock:
    text_block = MagicMock()
    text_block.type = "text"
    text_block.text = text

    block = MagicMock()
    block.type = "mcp_tool_result"
    block.tool_use_id = "call_123"
    block.content = [text_block]
    block.is_error = is_error
    return block


def test_parse_then_replay_anthropic_mcp_tool_result_preserves_is_error(
    mock_anthropic_client: MagicMock,
) -> None:
    """The provider error status must survive parsing, persistence, and replay."""
    client = create_test_anthropic_client(mock_anthropic_client)
    block = _mcp_tool_result_block(is_error=True, text="failed result")

    parsed = client._parse_contents_from_anthropic([block])
    restored = Message.from_dict(Message(role="tool", contents=parsed).to_dict())
    result = client._prepare_message_for_anthropic(restored)

    assert result["content"][0]["content"] == [{"type": "text", "text": "failed result"}]
    assert result["content"][0]["is_error"] is True


def test_process_stream_event_anthropic_mcp_tool_result_preserves_is_error(
    mock_anthropic_client: MagicMock,
) -> None:
    """Streaming MCP results must keep is_error through the real stream-event path."""
    client = create_test_anthropic_client(mock_anthropic_client)
    block = _mcp_tool_result_block(is_error=True, text="streamed failure")

    event = MagicMock()
    event.type = "content_block_start"
    event.content_block = block

    update = client._process_stream_event(event)
    assert update is not None

    restored = Message.from_dict(Message(role="tool", contents=update.contents).to_dict())
    result = client._prepare_message_for_anthropic(restored)

    assert result["content"][0]["content"] == [{"type": "text", "text": "streamed failure"}]
    assert result["content"][0]["is_error"] is True


def test_parse_then_replay_anthropic_mcp_tool_result_preserves_false_after_persistence(
    mock_anthropic_client: MagicMock,
) -> None:
    """A false MCP error status must survive message persistence and replay."""
    client = create_test_anthropic_client(mock_anthropic_client)
    parsed = client._parse_contents_from_anthropic([_mcp_tool_result_block(is_error=False)])
    restored = Message.from_dict(Message(role="tool", contents=parsed).to_dict())

    result = client._prepare_message_for_anthropic(restored)

    assert result["content"][0]["is_error"] is False


def test_parse_then_replay_anthropic_mcp_tool_result_without_is_error(
    mock_anthropic_client: MagicMock,
) -> None:
    """An absent provider error field must remain absent in the replay payload."""
    client = create_test_anthropic_client(mock_anthropic_client)
    text_block = MagicMock()
    text_block.type = "text"
    text_block.text = "result"

    block = MagicMock()
    block.type = "mcp_tool_result"
    block.tool_use_id = "call_without_error_flag"
    block.content = [text_block]
    # Deliberately do not set is_error; the parser must omit the metadata.

    parsed = client._parse_contents_from_anthropic([block])
    result = client._prepare_message_for_anthropic(Message(role="tool", contents=parsed))

    assert "is_error" not in result["content"][0]


@pytest.mark.parametrize(("is_error", "expected"), [(False, False), (None, None)])
def test_prepare_message_for_anthropic_mcp_server_tool_result_is_error_optional(
    mock_anthropic_client: MagicMock,
    is_error: bool | None,
    expected: bool | None,
) -> None:
    """A false status is preserved; a missing status is omitted."""
    client = create_test_anthropic_client(mock_anthropic_client)
    parsed = client._parse_contents_from_anthropic([_mcp_tool_result_block(is_error=is_error)])

    result = client._prepare_message_for_anthropic(Message(role="tool", contents=parsed))

    if expected is None:
        assert "is_error" not in result["content"][0]
    else:
        assert result["content"][0]["is_error"] is expected


@pytest.mark.parametrize(
    "output",
    [
        object(),
        b"binary",
        Content.from_text("single content"),
        MappingProxyType({"value": object()}),
    ],
)
def test_prepare_message_for_anthropic_rejects_unsupported_mcp_tool_result_output(
    mock_anthropic_client: MagicMock,
    output: Any,
) -> None:
    """Unsupported MCP output shapes fail explicitly instead of being stringified."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = Message(
        role="tool",
        contents=[Content.from_mcp_server_tool_result(call_id="mcp_call", output=output)],
    )

    with pytest.raises(ContentError):
        client._prepare_message_for_anthropic(message)


def test_prepare_messages_for_anthropic_with_system(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting messages list with system message."""
    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [
        Message(role="system", contents=["You are a helpful assistant."]),
        Message(role="user", contents=["Hello!"]),
    ]

    result = client._prepare_messages_for_anthropic(messages)

    # System message should be skipped
    assert len(result) == 1
    assert result[0]["role"] == "user"
    assert result[0]["content"][0]["text"] == "Hello!"


def test_prepare_messages_for_anthropic_without_system(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting messages list without system message."""
    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [
        Message(role="user", contents=["Hello!"]),
        Message(role="assistant", contents=["Hi there!"]),
    ]

    result = client._prepare_messages_for_anthropic(messages)

    assert len(result) == 3
    assert result[0]["role"] == "user"
    assert result[1]["role"] == "assistant"
    assert result[2]["role"] == "user"
    assert result[2]["content"] == "Continue"


def test_prepare_messages_for_anthropic_does_not_append_after_tool_use(
    mock_anthropic_client: MagicMock,
) -> None:
    """Do not append plain user text after assistant tool_use blocks."""
    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [
        Message(role="user", contents=["What's the weather?"]),
        Message(
            role="assistant",
            contents=[
                Content.from_function_call(
                    call_id="call_123",
                    name="get_weather",
                    arguments={"location": "Seattle"},
                )
            ],
        ),
    ]

    result = client._prepare_messages_for_anthropic(messages)

    assert len(result) == 2
    assert result[1]["role"] == "assistant"
    assert result[1]["content"][0]["type"] == "tool_use"


def test_prepare_messages_for_anthropic_splits_assistant_embedded_tool_results(
    mock_anthropic_client: MagicMock,
) -> None:
    """Assistant-embedded tool_result blocks must move to user-role Anthropic messages."""
    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_function_call(call_id="call_1", name="first", arguments={}),
                Content.from_function_result(call_id="call_1", result="ok"),
                Content.from_function_call(call_id="call_2", name="second", arguments={}),
            ],
        ),
    ]

    result = client._prepare_messages_for_anthropic(messages)

    assert [message["role"] for message in result] == ["assistant", "user", "assistant"]
    assert [[block["type"] for block in message["content"]] for message in result] == [
        ["tool_use"],
        ["tool_result"],
        ["tool_use"],
    ]
    assert result[1]["content"][0]["tool_use_id"] == "call_1"


@pytest.mark.parametrize("reload_history", [False, True], ids=["in_memory", "reloaded"])
def test_prepare_messages_preserves_parallel_server_tool_use(
    mock_anthropic_client: MagicMock,
    reload_history: bool,
) -> None:
    """A pending server tool remains server-owned while the local tool result is returned."""
    client = create_test_anthropic_client(mock_anthropic_client)
    server_call = MagicMock()
    server_call.type = "server_tool_use"
    server_call.id = "srvtoolu_search"
    server_call.name = "web_search"
    server_call.input = {"query": "Agent Framework"}
    server_call.caller = None
    local_call = MagicMock()
    local_call.type = "tool_use"
    local_call.id = "toolu_local"
    local_call.name = "local_value"
    local_call.input = {}

    messages = [
        Message(role="user", contents=["Run both tools"]),
        Message(role="assistant", contents=client._parse_contents_from_anthropic([server_call, local_call])),
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="toolu_local", result="local-ok")],
        ),
    ]
    if reload_history:
        messages = [Message.from_dict(message.to_dict()) for message in messages]

    result = client._prepare_messages_for_anthropic(messages)

    assert [message["role"] for message in result] == ["user", "assistant", "user"]
    assert [block["type"] for block in result[1]["content"]] == ["server_tool_use", "tool_use"]
    assert result[1]["content"][0]["id"] == "srvtoolu_search"
    assert result[2]["content"][0]["type"] == "tool_result"
    assert result[2]["content"][0]["tool_use_id"] == "toolu_local"


@pytest.mark.parametrize("reload_history", [False, True], ids=["in_memory", "reloaded"])
def test_prepare_messages_preserves_reused_server_tool_call_ids(
    mock_anthropic_client: MagicMock,
    reload_history: bool,
) -> None:
    """A completed server call does not change a later occurrence that reuses its call ID."""
    client = create_test_anthropic_client(mock_anthropic_client)
    first_call = Content.from_function_call(
        call_id="srvtoolu_search",
        name="web_search",
        arguments={"query": "first"},
        informational_only=True,
        hosted=True,
        additional_properties={"anthropic": {"server_tool_block": {"type": "server_tool_use"}}},
    )
    first_result = Content.from_function_result(
        call_id="srvtoolu_search",
        result="first results",
        additional_properties={
            "anthropic": {
                "server_tool_block": {
                    "type": "web_search_tool_result",
                    "content": [
                        {
                            "type": "web_search_result",
                            "url": "https://example.com/first",
                            "title": "First",
                            "encrypted_content": "first-state",
                        }
                    ],
                }
            }
        },
    )
    second_call = Content.from_function_call(
        call_id="srvtoolu_search",
        name="web_search",
        arguments={"query": "second"},
        informational_only=True,
        hosted=True,
        additional_properties={"anthropic": {"server_tool_block": {"type": "server_tool_use"}}},
    )
    messages = [
        Message(role="user", contents=["Search once."]),
        Message(role="assistant", contents=[first_call]),
        Message(role="assistant", contents=[first_result, Content.from_text("First search done.")]),
        Message(role="user", contents=["Search again."]),
        Message(role="assistant", contents=[second_call]),
    ]
    if reload_history:
        messages = [Message.from_dict(message.to_dict()) for message in messages]

    result = client._prepare_messages_for_anthropic(messages)
    blocks = [
        block
        for message in result
        if isinstance(message["content"], list)
        for block in message["content"]
        if block["type"] != "text"
    ]

    assert [(block["type"], block.get("id") or block.get("tool_use_id")) for block in blocks] == [
        ("server_tool_use", "srvtoolu_search"),
        ("web_search_tool_result", "srvtoolu_search"),
        ("server_tool_use", "srvtoolu_search"),
    ]
    assert blocks[0]["input"] == {"query": "first"}
    assert blocks[1]["content"][0]["encrypted_content"] == "first-state"
    assert blocks[2]["input"] == {"query": "second"}


@pytest.mark.parametrize(
    "content",
    [
        Content.from_code_interpreter_tool_call(call_id="code-call"),
        Content.from_code_interpreter_tool_result(call_id="code-call"),
        Content.from_shell_tool_result(call_id="shell-call"),
        Content.from_mcp_server_tool_call(
            call_id="mcp-call",
            tool_name="search_docs",
            server_name="docs",
            arguments={},
        ),
        Content.from_function_result(call_id="srvtoolu_editor", result="editor output"),
        Content.from_mcp_server_tool_result(call_id="mcp-call", output=[Content.from_text("mcp output")]),
    ],
    ids=["code_call", "code_result", "shell_result", "mcp_call", "native_function_result", "mcp_result"],
)
def test_pause_turn_replay_rejects_unsupported_native_tool_content(
    mock_anthropic_client: MagicMock,
    content: Content,
) -> None:
    """Automatic continuation must not silently drop native tool content."""
    client = create_test_anthropic_client(mock_anthropic_client)
    run_options: dict[str, Any] = {"messages": []}

    appended = client._append_pause_turn_messages_for_anthropic(
        run_options,
        [Message(role="assistant", contents=[content])],
        _AnthropicRequestState(),
    )

    assert appended is False
    assert run_options["messages"] == []


# Tool Conversion Tests


def test_prepare_tools_for_anthropic_tool(mock_anthropic_client: MagicMock) -> None:
    """Test converting FunctionTool to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)

    @tool(approval_mode="never_require")
    def get_weather(
        location: Annotated[str, Field(description="Location to get weather for")],
    ) -> str:
        """Get weather for a location."""
        return f"Weather for {location}"

    chat_options = ChatOptions(tools=[get_weather])
    result = client._prepare_tools_for_anthropic(chat_options)

    assert result is not None
    assert "tools" in result
    assert len(result["tools"]) == 1
    assert result["tools"][0]["type"] == "custom"
    assert result["tools"][0]["name"] == "get_weather"
    assert "Get weather for a location" in result["tools"][0]["description"]


def test_prepare_tools_for_anthropic_single_tool(mock_anthropic_client: MagicMock) -> None:
    """Test converting a single FunctionTool to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)

    @tool(approval_mode="never_require")
    def get_weather(
        location: Annotated[str, Field(description="Location to get weather for")],
    ) -> str:
        """Get weather for a location."""
        return f"Weather for {location}"

    chat_options = ChatOptions(tools=get_weather)
    result = client._prepare_tools_for_anthropic(chat_options)

    assert result is not None
    assert "tools" in result
    assert len(result["tools"]) == 1
    assert result["tools"][0]["type"] == "custom"
    assert result["tools"][0]["name"] == "get_weather"


def test_prepare_tools_for_anthropic_web_search(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting web_search dict tool to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)
    chat_options = ChatOptions(tools=[client.get_web_search_tool()])

    result = client._prepare_tools_for_anthropic(chat_options)

    assert result is not None
    assert "tools" in result
    assert len(result["tools"]) == 1
    assert result["tools"][0]["type"] == "web_search_20250305"
    assert result["tools"][0]["name"] == "web_search"


def test_prepare_tools_for_anthropic_code_interpreter(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting code_interpreter dict tool to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)
    chat_options = ChatOptions(tools=[client.get_code_interpreter_tool()])

    result = client._prepare_tools_for_anthropic(chat_options)

    assert result is not None
    assert "tools" in result
    assert len(result["tools"]) == 1
    assert result["tools"][0]["type"] == "code_execution_20250825"
    assert result["tools"][0]["name"] == "code_execution"


def _dummy_bash(command: str) -> str:
    return f"executed: {command}"


def test_prepare_tools_for_anthropic_shell_tool(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting tool-decorated FunctionTool to Anthropic bash format."""
    client = create_test_anthropic_client(mock_anthropic_client)

    @tool(kind=SHELL_TOOL_KIND_VALUE)
    def run_bash(command: str) -> str:
        return _dummy_bash(command)

    chat_options = ChatOptions(tools=[run_bash])

    result = client._prepare_tools_for_anthropic(chat_options)

    assert result is not None
    assert "tools" in result
    assert len(result["tools"]) == 1
    assert result["tools"][0]["type"] == "bash_20250124"
    assert result["tools"][0]["name"] == "bash"


def test_prepare_tools_for_anthropic_shell_tool_custom_type(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test shell tool with custom type via additional_properties."""
    client = create_test_anthropic_client(mock_anthropic_client)

    @tool(kind=SHELL_TOOL_KIND_VALUE, additional_properties={"type": "bash_20241022"})
    def run_bash(command: str) -> str:
        return _dummy_bash(command)

    chat_options = ChatOptions(tools=[run_bash])

    result = client._prepare_tools_for_anthropic(chat_options)

    assert result is not None
    assert "tools" in result
    assert result["tools"][0]["type"] == "bash_20241022"
    assert result["tools"][0]["name"] == "bash"


def test_prepare_tools_for_anthropic_shell_tool_does_not_mutate_name(
    mock_anthropic_client: MagicMock,
) -> None:
    """Shell tool API name should be 'bash' without mutating local FunctionTool name."""
    client = create_test_anthropic_client(mock_anthropic_client)

    @tool(
        name="run_local_shell",
        approval_mode="never_require",
        kind=SHELL_TOOL_KIND_VALUE,
    )
    def run_local_shell(command: str) -> str:
        return command

    chat_options = ChatOptions(tools=[run_local_shell])
    result = client._prepare_tools_for_anthropic(chat_options)

    assert result is not None
    assert result["tools"][0]["name"] == "bash"
    assert run_local_shell.name == "run_local_shell"


def test_get_shell_tool_reuses_function_tool_instance(
    mock_anthropic_client: MagicMock,
) -> None:
    """Passing a FunctionTool should update and return the same tool instance."""
    client = create_test_anthropic_client(mock_anthropic_client)

    @tool(name="run_shell", approval_mode="never_require")
    def run_shell(command: str) -> str:
        return command

    shell_tool = client.get_shell_tool(
        func=run_shell,
        description="Run local bash",
        approval_mode="always_require",
    )

    assert shell_tool is run_shell
    assert shell_tool.kind == SHELL_TOOL_KIND_VALUE
    assert shell_tool.description == "Run local bash"
    assert shell_tool.approval_mode == "always_require"


def test_prepare_tools_for_anthropic_mcp_tool(mock_anthropic_client: MagicMock) -> None:
    """Test converting MCP dict tool to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)
    chat_options = ChatOptions(tools=[client.get_mcp_tool(name="test-mcp", url="https://example.com/mcp")])

    result = client._prepare_tools_for_anthropic(chat_options)

    assert result is not None
    assert "mcp_servers" in result
    assert len(result["mcp_servers"]) == 1
    assert result["mcp_servers"][0]["type"] == "url"
    assert result["mcp_servers"][0]["name"] == "test-mcp"
    assert result["mcp_servers"][0]["url"] == "https://example.com/mcp"


def test_prepare_tools_for_anthropic_mcp_with_auth(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting MCP dict tool with authorization token."""
    client = create_test_anthropic_client(mock_anthropic_client)
    # Use the static method with authorization_token
    mcp_tool = client.get_mcp_tool(
        name="test-mcp",
        url="https://example.com/mcp",
        authorization_token="Bearer token123",
    )
    chat_options = ChatOptions(tools=[mcp_tool])

    result = client._prepare_tools_for_anthropic(chat_options)

    assert result is not None
    assert "mcp_servers" in result
    # The authorization_token should be passed through
    assert "authorization_token" in result["mcp_servers"][0]
    assert result["mcp_servers"][0]["authorization_token"] == "Bearer token123"


def test_prepare_tools_for_anthropic_dict_tool(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test converting dict tool to Anthropic format."""
    client = create_test_anthropic_client(mock_anthropic_client)
    chat_options = ChatOptions(tools=[{"type": "custom", "name": "custom_tool", "description": "A custom tool"}])

    result = client._prepare_tools_for_anthropic(chat_options)

    assert result is not None
    assert "tools" in result
    assert len(result["tools"]) == 1
    assert result["tools"][0]["name"] == "custom_tool"


def test_prepare_tools_for_anthropic_single_dict_tool(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test passing through a single dict tool."""
    client = create_test_anthropic_client(mock_anthropic_client)
    chat_options = ChatOptions(tools={"type": "custom", "name": "custom_tool", "description": "A custom tool"})

    result = client._prepare_tools_for_anthropic(chat_options)

    assert result is not None
    assert "tools" in result
    assert len(result["tools"]) == 1
    assert result["tools"][0]["name"] == "custom_tool"


def test_prepare_tools_for_anthropic_none(mock_anthropic_client: MagicMock) -> None:
    """Test converting None tools."""
    client = create_test_anthropic_client(mock_anthropic_client)
    chat_options = ChatOptions()

    result = client._prepare_tools_for_anthropic(chat_options)

    assert result is None


# Run Options Tests


async def test_prepare_options_basic(mock_anthropic_client: MagicMock) -> None:
    """Test _prepare_options with basic ChatOptions."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=["Hello"])]
    chat_options = ChatOptions(max_tokens=100)

    run_options = client._prepare_options(messages, chat_options)

    assert run_options["model"] == client.model
    assert run_options["max_tokens"] == 100
    assert "messages" in run_options


async def test_prepare_options_with_system_message(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test _prepare_options with system message."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [
        Message(role="system", contents=["You are helpful."]),
        Message(role="user", contents=["Hello"]),
    ]
    chat_options = ChatOptions()

    run_options = client._prepare_options(messages, chat_options)

    assert run_options["system"] == "You are helpful."
    assert len(run_options["messages"]) == 1  # System message not in messages list


async def test_prepare_options_with_text_instructions_and_system_message(
    mock_anthropic_client: MagicMock,
) -> None:
    """Text instructions should preserve an existing leading system message."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [
        Message(role="system", contents=["You are helpful."]),
        Message(role="user", contents=["Hello"]),
    ]

    run_options = client._prepare_options(messages, {"instructions": "Be concise."})

    assert run_options["system"] == "Be concise.\n\nYou are helpful."
    assert len(run_options["messages"]) == 1


async def test_prepare_options_with_structured_system_blocks(
    mock_anthropic_client: MagicMock,
) -> None:
    """Structured Anthropic instructions should populate the system request parameter."""
    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [Message(role="user", contents=["Hello"])]
    system_blocks = [
        {
            "type": "text",
            "text": "Stable instructions",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }
    ]

    run_options = client._prepare_options(messages, {"instructions": system_blocks})

    assert run_options["system"] == system_blocks
    assert run_options["messages"][0]["role"] == "user"


async def test_prepare_options_structured_system_blocks_reject_conflicts(
    mock_anthropic_client: MagicMock,
) -> None:
    """Structured system blocks should not silently merge with other system instruction sources."""
    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [Message(role="system", contents=["Generic system"]), Message(role="user", contents=["Hello"])]
    options = {"instructions": [{"type": "text", "text": "Structured"}]}

    with pytest.raises(ValueError, match="structured Anthropic instructions"):
        client._prepare_options(messages, options)


async def test_prepare_options_wraps_appended_text_instructions_as_system_blocks(
    mock_anthropic_client: MagicMock,
) -> None:
    """Text appended to structured blocks should become an additional text block."""
    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [Message(role="user", contents=["Hello"])]
    cached_block = {
        "type": "text",
        "text": "Stable instructions",
        "cache_control": {"type": "ephemeral", "ttl": "1h"},
    }

    run_options = client._prepare_options(messages, {"instructions": [cached_block, "Appended instructions"]})

    assert run_options["system"] == [cached_block, {"type": "text", "text": "Appended instructions"}]


async def test_prepare_options_wraps_a_single_structured_mapping_as_system_blocks(
    mock_anthropic_client: MagicMock,
) -> None:
    """A lone system block mapping should be normalized into a one-element block list."""
    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [Message(role="user", contents=["Hello"])]
    block = {"type": "text", "text": "Stable instructions"}

    run_options = client._prepare_options(messages, {"instructions": block})

    assert run_options["system"] == [block]


@pytest.mark.parametrize("with_skills", [False, True], ids=["without_skills_provider", "with_skills_provider"])
async def test_agent_run_preserves_structured_system_blocks(with_skills: bool) -> None:
    """Regression test for #7700.

    Structured system blocks must survive the public ``Agent.run()`` path whether or not a context
    provider contributes instructions. Contributed instructions are appended as an extra system block
    instead of collapsing the blocks into a string, which would disable Anthropic prompt caching.
    """
    requests: list[dict[str, Any]] = []

    async def create(**kwargs: Any) -> BetaMessage:
        requests.append(kwargs)
        return BetaMessage(
            id="msg_test",
            content=[BetaTextBlock(type="text", text="ok")],
            model="claude-3-5-sonnet-20241022",
            role="assistant",
            stop_reason="end_turn",
            type="message",
            usage=BetaUsage(input_tokens=1, output_tokens=1),
        )

    transport = MagicMock()
    transport.base_url = "https://example.invalid"
    transport.beta.messages.create = create

    system_blocks = [
        {
            "type": "text",
            "text": "Stable instructions that should be cached.",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        },
        {"type": "text", "text": "Dynamic request context that should not be cached."},
    ]
    context_providers = []
    if with_skills:
        skill = InlineSkill(
            frontmatter=SkillFrontmatter(name="example-skill", description="A generic standalone example skill."),
            instructions="Use this generic skill when asked for an example.",
        )
        context_providers.append(
            SkillsProvider(
                [skill],
                disable_load_skill_approval=True,
                disable_read_skill_resource_approval=True,
            )
        )

    agent = Agent(
        client=AnthropicClient(anthropic_client=transport, model="claude-3-5-sonnet-20241022"),
        default_options=cast(  # type: ignore[arg-type]
            AnthropicChatOptions,
            {"model": "claude-3-5-sonnet-20241022", "max_tokens": 64, "instructions": system_blocks},
        ),
        context_providers=context_providers,
    )

    async with agent:
        await agent.run("Hello")

    system = requests[0]["system"]
    # The cached prefix must stay byte-identical so the cache breakpoint keeps matching.
    assert system[: len(system_blocks)] == system_blocks

    if not with_skills:
        assert system == system_blocks
        return

    assert len(system) == len(system_blocks) + 1
    assert system[-1]["type"] == "text"
    assert "example-skill" in system[-1]["text"]


async def test_prepare_options_splits_assistant_embedded_tool_results(
    mock_anthropic_client: MagicMock,
) -> None:
    """Final Anthropic request kwargs should contain Anthropic-valid tool_result role groups."""
    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [
        Message(role="user", contents=["Run both tools."]),
        Message(
            role="assistant",
            contents=[
                Content.from_function_call(call_id="call_1", name="first", arguments={}),
                Content.from_function_result(call_id="call_1", result="ok"),
                Content.from_function_call(call_id="call_2", name="second", arguments={}),
            ],
        ),
    ]
    chat_options = ChatOptions()

    run_options = client._prepare_options(messages, chat_options)

    prepared_messages = run_options["messages"]
    assert [message["role"] for message in prepared_messages] == ["user", "assistant", "user", "assistant"]
    assert [[block["type"] for block in message["content"]] for message in prepared_messages[1:]] == [
        ["tool_use"],
        ["tool_result"],
        ["tool_use"],
    ]


async def test_anthropic_shell_tool_is_invoked_in_function_loop(
    mock_anthropic_client: MagicMock,
) -> None:
    """Function invocation loop should execute shell tool when Anthropic returns bash tool_use."""
    client = create_test_anthropic_client(mock_anthropic_client)
    executed_commands: list[str] = []

    def run_local_shell(command: str) -> str:
        executed_commands.append(command)
        return f"executed: {command}"

    shell_tool_instance = client.get_shell_tool(func=run_local_shell, approval_mode="never_require")

    mock_tool_use = MagicMock()
    mock_tool_use.type = "tool_use"
    mock_tool_use.id = "call_bash_loop"
    mock_tool_use.name = "bash"
    mock_tool_use.input = {"command": "pwd"}

    first_message = MagicMock()
    first_message.id = "msg_1"
    first_message.content = [mock_tool_use]
    first_message.usage = None
    first_message.model = "claude-test"
    first_message.stop_reason = "tool_use"

    mock_text_block = MagicMock()
    mock_text_block.type = "text"
    mock_text_block.text = "Done"

    second_message = MagicMock()
    second_message.id = "msg_2"
    second_message.content = [mock_text_block]
    second_message.usage = None
    second_message.model = "claude-test"
    second_message.stop_reason = "end_turn"

    mock_anthropic_client.beta.messages.create.side_effect = [
        first_message,
        second_message,
    ]

    await client.get_response(
        messages=[Message(role="user", contents=["Run pwd"])],
        options={"tools": [shell_tool_instance], "max_tokens": 64},
    )

    assert executed_commands == ["pwd"]
    assert mock_anthropic_client.beta.messages.create.call_count == 2
    second_request_messages = mock_anthropic_client.beta.messages.create.call_args_list[1].kwargs["messages"]
    tool_results = [
        block
        for message in second_request_messages
        for block in message.get("content", [])
        if block.get("type") == "tool_result"
    ]
    assert len(tool_results) == 1
    assert tool_results[0]["tool_use_id"] == "call_bash_loop"
    tool_content = tool_results[0]["content"]
    assert isinstance(tool_content, list)
    assert any("executed: pwd" in item.get("text", "") for item in tool_content)


async def test_prepare_options_with_tool_choice_auto(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test _prepare_options with auto tool choice."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=["Hello"])]
    chat_options = ChatOptions(tool_choice="auto", allow_multiple_tool_calls=False)

    run_options = client._prepare_options(messages, chat_options)

    assert run_options["tool_choice"]["type"] == "auto"
    assert run_options["tool_choice"]["disable_parallel_tool_use"] is True
    assert "allow_multiple_tool_calls" not in run_options


async def test_prepare_options_allow_multiple_tool_calls_without_tool_choice(
    mock_anthropic_client: MagicMock,
) -> None:
    """allow_multiple_tool_calls=False must disable parallel tool use even when tool_choice is unset."""
    client = create_test_anthropic_client(mock_anthropic_client)

    @tool(approval_mode="never_require")
    def get_weather(city: str) -> str:
        """Get the weather."""
        return f"sunny in {city}"

    messages = [Message(role="user", contents=["Weather in Paris and Rome?"])]
    run_options = client._prepare_options(messages, {"tools": [get_weather], "allow_multiple_tool_calls": False})

    assert run_options["tool_choice"]["type"] == "auto"
    assert run_options["tool_choice"]["disable_parallel_tool_use"] is True


async def test_function_loop_keeps_parallel_tool_use_disabled_after_required_tool_choice(
    mock_anthropic_client: MagicMock,
) -> None:
    """After the loop resets tool_choice='required', later requests must still disable parallel tool use."""
    client = create_test_anthropic_client(mock_anthropic_client)

    @tool(approval_mode="never_require")
    def get_weather(city: str) -> str:
        """Get the weather."""
        return f"sunny in {city}"

    usage = BetaUsage(input_tokens=10, output_tokens=5)
    mock_anthropic_client.beta.messages.create.side_effect = [
        BetaMessage(
            id="msg_1",
            type="message",
            role="assistant",
            model="claude-test",
            content=[BetaToolUseBlock(type="tool_use", id="toolu_1", name="get_weather", input={"city": "Paris"})],
            stop_reason="tool_use",
            usage=usage,
        ),
        BetaMessage(
            id="msg_2",
            type="message",
            role="assistant",
            model="claude-test",
            content=[BetaToolUseBlock(type="tool_use", id="toolu_2", name="get_weather", input={"city": "Rome"})],
            stop_reason="tool_use",
            usage=usage,
        ),
        BetaMessage(
            id="msg_3",
            type="message",
            role="assistant",
            model="claude-test",
            content=[BetaTextBlock(type="text", text="Sunny in both.")],
            stop_reason="end_turn",
            usage=usage,
        ),
    ]

    await client.get_response(
        [Message(role="user", contents=["Weather in Paris and Rome?"])],
        options={"tools": [get_weather], "tool_choice": "required", "allow_multiple_tool_calls": False},
    )

    calls = mock_anthropic_client.beta.messages.create.call_args_list
    assert len(calls) == 3
    assert calls[0].kwargs["tool_choice"]["type"] == "any"
    assert calls[0].kwargs["tool_choice"]["disable_parallel_tool_use"] is True
    for call in calls[1:]:
        tool_choice = call.kwargs.get("tool_choice")
        assert tool_choice is not None
        assert tool_choice["type"] == "auto"
        assert tool_choice["disable_parallel_tool_use"] is True


async def test_prepare_options_with_tool_choice_required(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test _prepare_options with required tool choice."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=["Hello"])]
    # For required with specific function, need to pass as dict
    chat_options = ChatOptions(tool_choice={"mode": "required", "required_function_name": "get_weather"})

    run_options = client._prepare_options(messages, chat_options)

    assert run_options["tool_choice"]["type"] == "tool"
    assert run_options["tool_choice"]["name"] == "get_weather"


async def test_prepare_options_with_tool_choice_none(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test _prepare_options with none tool choice."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=["Hello"])]
    chat_options = ChatOptions(tool_choice="none")

    run_options = client._prepare_options(messages, chat_options)

    assert run_options["tool_choice"]["type"] == "none"


async def test_prepare_options_with_tools(mock_anthropic_client: MagicMock) -> None:
    """Test _prepare_options with tools."""
    client = create_test_anthropic_client(mock_anthropic_client)

    @tool(approval_mode="never_require")
    def get_weather(location: str) -> str:
        """Get weather for a location."""
        return f"Weather for {location}"

    messages = [Message(role="user", contents=["Hello"])]
    chat_options = ChatOptions(tools=[get_weather])

    run_options = client._prepare_options(messages, chat_options)

    assert "tools" in run_options
    assert len(run_options["tools"]) == 1


async def test_prepare_options_with_stop_sequences(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test _prepare_options with stop sequences."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=["Hello"])]
    chat_options = ChatOptions(stop=["STOP", "END"])

    run_options = client._prepare_options(messages, chat_options)

    assert run_options["stop_sequences"] == ["STOP", "END"]


def test_prepare_options_ignores_unsupported_sampling_options(
    mock_anthropic_client: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unsupported sampling options are dropped before calling Anthropic SDK 1.x."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=["Hello"])]
    chat_options = {"temperature": 0.7, "top_p": 0.9, "top_k": 40}

    with caplog.at_level(logging.WARNING, logger="agent_framework.anthropic"):
        run_options = client._prepare_options(messages, chat_options)

    assert "temperature" not in run_options
    assert "top_p" not in run_options
    assert "top_k" not in run_options
    assert "Ignoring unsupported Anthropic sampling options: temperature, top_p, top_k" in caplog.text


async def test_prepare_options_excludes_stream_option(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test _prepare_options excludes stream when stream is provided in options."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=["Hello"])]
    chat_options: dict[str, Any] = {"stream": True, "max_tokens": 100}

    run_options = client._prepare_options(messages, chat_options)

    assert "stream" not in run_options


def test_prepare_betas_uses_only_required_default_flags(
    mock_anthropic_client: MagicMock,
) -> None:
    """GA features must not add redundant beta headers."""
    client = create_test_anthropic_client(mock_anthropic_client)

    assert client._prepare_betas({}) == {"mcp-client-2025-04-04"}


async def test_prepare_options_consumes_additional_beta_flags(
    mock_anthropic_client: MagicMock,
) -> None:
    """Per-run additional_beta_flags must be folded into betas, not forwarded raw.

    Regression test for https://github.com/microsoft/agent-framework/issues/5764:
    the key survived into run_options and was passed straight through to
    ``AsyncMessages.create()``, which rejects it with
    ``TypeError: got an unexpected keyword argument 'additional_beta_flags'``.
    """
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=["Hello"])]
    chat_options: dict[str, Any] = {"additional_beta_flags": ["extended-cache-ttl-2025-04-11"]}

    run_options = client._prepare_options(messages, chat_options)

    assert "additional_beta_flags" not in run_options
    assert "extended-cache-ttl-2025-04-11" in run_options["betas"]


async def test_prepare_options_drops_additional_beta_flags_passed_as_kwarg(
    mock_anthropic_client: MagicMock,
) -> None:
    """additional_beta_flags must also be excluded when passed as a raw kwarg,
    not just via the options dict.

    Flagged in code review on the fix for #5764: the initial fix only excluded
    the key from the options-dict copy, but filtered_kwargs (built from
    **kwargs at the call site) had no equivalent exclusion, so
    ``_prepare_options(messages, {}, additional_beta_flags=[...])`` would still
    forward the raw key and reproduce the same TypeError.
    """
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=["Hello"])]

    run_options = client._prepare_options(messages, {}, additional_beta_flags=["extended-cache-ttl-2025-04-11"])

    assert "additional_beta_flags" not in run_options


async def test_prepare_options_filters_internal_kwargs(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test _prepare_options filters internal framework kwargs.

    Internal kwargs like _function_middleware_pipeline, thread, and middleware
    should be filtered out before being passed to the Anthropic API.
    """
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=["Hello"])]
    chat_options: ChatOptions = {}

    # Simulate internal kwargs that get passed through the middleware pipeline
    internal_kwargs = {
        "_function_middleware_pipeline": object(),
        "_chat_middleware_pipeline": object(),
        "_any_underscore_prefixed": object(),
        "thread": object(),
        "middleware": [object()],
    }

    run_options = client._prepare_options(messages, chat_options, **internal_kwargs)

    # Internal kwargs should be filtered out
    assert "_function_middleware_pipeline" not in run_options
    assert "_chat_middleware_pipeline" not in run_options
    assert "_any_underscore_prefixed" not in run_options
    assert "thread" not in run_options
    assert "middleware" not in run_options


# Response Processing Tests


def test_process_message_basic(mock_anthropic_client: MagicMock) -> None:
    """Test _process_message with basic text response."""
    client = create_test_anthropic_client(mock_anthropic_client)

    mock_message = MagicMock(spec=BetaMessage)
    mock_message.id = "msg_123"
    mock_message.model = "claude-3-5-sonnet-20241022"
    mock_message.content = [BetaTextBlock(type="text", text="Hello there!")]
    mock_message.usage = BetaUsage(input_tokens=10, output_tokens=5)
    mock_message.stop_reason = "end_turn"

    response = client._process_message(mock_message, {})

    assert response.response_id == "msg_123"
    assert response.model == "claude-3-5-sonnet-20241022"
    assert len(response.messages) == 1
    assert response.messages[0].role == "assistant"
    assert response.messages[0].message_id == "msg_123"
    assert len(response.messages[0].contents) == 1
    assert response.messages[0].contents[0].type == "text"
    assert response.messages[0].contents[0].text == "Hello there!"
    assert response.finish_reason == "stop"
    assert response.usage_details is not None
    assert response.usage_details["input_token_count"] == 10
    assert response.usage_details["output_token_count"] == 5


def test_process_message_with_dict_response_format(mock_anthropic_client: MagicMock) -> None:
    """_process_message should preserve dict response_format values for response.value parsing."""
    client = create_test_anthropic_client(mock_anthropic_client)

    mock_message = MagicMock(spec=BetaMessage)
    mock_message.id = "msg_123"
    mock_message.model = "claude-3-5-sonnet-20241022"
    mock_message.content = [BetaTextBlock(type="text", text='{"greeting": "Hello"}')]
    mock_message.usage = BetaUsage(input_tokens=10, output_tokens=5)
    mock_message.stop_reason = "end_turn"

    response = client._process_message(
        mock_message,
        options={"response_format": {"type": "object", "properties": {"greeting": {"type": "string"}}}},
    )

    assert response.value is not None
    assert isinstance(response.value, dict)
    assert response.value["greeting"] == "Hello"


def test_process_message_with_tool_use(mock_anthropic_client: MagicMock) -> None:
    """Test _process_message with tool use."""
    client = create_test_anthropic_client(mock_anthropic_client)

    mock_message = MagicMock(spec=BetaMessage)
    mock_message.id = "msg_123"
    mock_message.model = "claude-3-5-sonnet-20241022"
    mock_message.content = [
        BetaToolUseBlock(
            type="tool_use",
            id="call_123",
            name="get_weather",
            input={"location": "San Francisco"},
        )
    ]
    mock_message.usage = BetaUsage(input_tokens=10, output_tokens=5)
    mock_message.stop_reason = "tool_use"

    response = client._process_message(mock_message, {})

    assert len(response.messages[0].contents) == 1
    assert response.messages[0].contents[0].type == "function_call"
    assert response.messages[0].contents[0].call_id == "call_123"
    assert response.messages[0].contents[0].name == "get_weather"
    assert response.finish_reason == "tool_calls"


@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [
        ("end_turn", "stop"),
        ("stop_sequence", "stop"),
        ("pause_turn", "pause_turn"),
        ("max_tokens", "length"),
        ("tool_use", "tool_calls"),
        ("refusal", "content_filter"),
        # Not in FINISH_REASON_MAP: passed through instead of dropped.
        ("model_context_window_exceeded", "model_context_window_exceeded"),
        (None, None),
    ],
)
def test_process_message_finish_reason(
    mock_anthropic_client: MagicMock, stop_reason: str | None, expected: str | None
) -> None:
    """Known stop reasons map, unmapped ones are preserved, and an absent one stays absent."""
    client = create_test_anthropic_client(mock_anthropic_client)

    mock_message = MagicMock(spec=BetaMessage)
    mock_message.id = "msg_123"
    mock_message.model = "claude-3-5-sonnet-20241022"
    mock_message.content = [BetaTextBlock(type="text", text="Hello there!")]
    mock_message.usage = BetaUsage(input_tokens=10, output_tokens=5)
    mock_message.stop_reason = stop_reason

    response = client._process_message(mock_message, {})

    assert response.finish_reason == expected


def test_process_stream_event_preserves_unmapped_stop_reason(mock_anthropic_client: MagicMock) -> None:
    """Streaming message_delta events pass an unmapped stop reason through unchanged."""
    client = create_test_anthropic_client(mock_anthropic_client)

    mock_event = MagicMock()
    mock_event.type = "message_delta"
    mock_event.usage = None
    mock_event.delta.stop_reason = "model_context_window_exceeded"

    result = client._process_stream_event(mock_event)

    assert result is not None
    assert result.finish_reason == "model_context_window_exceeded"


def test_process_stream_event_message_start_preserves_unmapped_stop_reason(
    mock_anthropic_client: MagicMock,
) -> None:
    """Streaming message_start events pass an unmapped stop reason through unchanged."""
    client = create_test_anthropic_client(mock_anthropic_client)

    mock_event = MagicMock()
    mock_event.type = "message_start"
    mock_event.message.id = "msg_abc"
    mock_event.message.role = "assistant"
    mock_event.message.model = "claude-3-5-sonnet-20241022"
    mock_event.message.content = []
    mock_event.message.usage = None
    mock_event.message.stop_reason = "model_context_window_exceeded"

    result = client._process_stream_event(mock_event)

    assert result is not None
    assert result.finish_reason == "model_context_window_exceeded"


def test_parse_usage_from_anthropic_basic(mock_anthropic_client: MagicMock) -> None:
    """Test _parse_usage_from_anthropic with basic usage."""
    client = create_test_anthropic_client(mock_anthropic_client)

    usage = BetaUsage(input_tokens=10, output_tokens=5)
    result = client._parse_usage_from_anthropic(usage)

    assert result is not None
    assert result["input_token_count"] == 10
    assert result["output_token_count"] == 5


def test_parse_usage_from_anthropic_none(mock_anthropic_client: MagicMock) -> None:
    """Test _parse_usage_from_anthropic with None usage."""
    client = create_test_anthropic_client(mock_anthropic_client)

    result = client._parse_usage_from_anthropic(None)

    assert result is None


def test_parse_contents_from_anthropic_text(mock_anthropic_client: MagicMock) -> None:
    """Test _parse_contents_from_anthropic with text content."""
    client = create_test_anthropic_client(mock_anthropic_client)

    content = [BetaTextBlock(type="text", text="Hello!")]
    result = client._parse_contents_from_anthropic(content)

    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text == "Hello!"


def test_parse_contents_preserves_redacted_thinking(
    mock_anthropic_client: MagicMock,
) -> None:
    """Redacted reasoning is kept as an opaque reasoning item instead of being dropped."""
    client = create_test_anthropic_client(mock_anthropic_client)
    request_state = _AnthropicRequestState()

    result = client._parse_contents_from_anthropic(
        [BetaRedactedThinkingBlock(type="redacted_thinking", data="opaque")],
        request_state,
    )

    assert len(result) == 1
    assert result[0].type == "text_reasoning"
    assert result[0].text is None
    assert result[0].protected_data == "opaque"
    assert result[0].additional_properties["anthropic"]["reasoning_block"] == "redacted_thinking"
    assert request_state.dropped_content_types == set()


def test_parse_contents_from_anthropic_tool_use(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test _parse_contents_from_anthropic with tool use."""
    client = create_test_anthropic_client(mock_anthropic_client)

    content = [
        BetaToolUseBlock(
            type="tool_use",
            id="call_123",
            name="get_weather",
            input={"location": "SF"},
        )
    ]
    result = client._parse_contents_from_anthropic(content)

    assert len(result) == 1
    assert result[0].type == "function_call"
    assert result[0].call_id == "call_123"
    assert result[0].name == "get_weather"


def test_parse_contents_from_anthropic_input_json_delta_no_duplicate_name(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test that input_json_delta events have empty name to prevent duplicate ToolCallStartEvents.

    When streaming tool calls, the initial tool_use event provides the name,
    and subsequent input_json_delta events should have name="" to prevent
    ag-ui from emitting duplicate ToolCallStartEvents.
    """
    client = create_test_anthropic_client(mock_anthropic_client)
    request_state = _AnthropicRequestState()

    # First, simulate a tool_use event that establishes the active call.
    tool_use_content = MagicMock()
    tool_use_content.type = "tool_use"
    tool_use_content.id = "call_123"
    tool_use_content.name = "get_weather"
    tool_use_content.input = {}

    result = client._parse_contents_from_anthropic([tool_use_content], request_state)
    assert len(result) == 1
    assert result[0].type == "function_call"
    assert result[0].call_id == "call_123"
    assert result[0].name == "get_weather"  # Initial event has name

    # Now simulate input_json_delta events (argument streaming)
    delta_content_1 = MagicMock()
    delta_content_1.type = "input_json_delta"
    delta_content_1.partial_json = '{"location":'

    result = client._parse_contents_from_anthropic([delta_content_1], request_state)
    assert len(result) == 1
    assert result[0].type == "function_call"
    assert result[0].call_id == "call_123"
    assert result[0].name == ""  # Delta events should have empty name
    assert result[0].arguments == '{"location":'

    # Another delta
    delta_content_2 = MagicMock()
    delta_content_2.type = "input_json_delta"
    delta_content_2.partial_json = '"San Francisco"}'

    result = client._parse_contents_from_anthropic([delta_content_2], request_state)
    assert len(result) == 1
    assert result[0].type == "function_call"
    assert result[0].call_id == "call_123"
    assert result[0].name == ""  # Still empty name for subsequent deltas
    assert result[0].arguments == '"San Francisco"}'


def test_parse_contents_server_tool_use_input_json_delta_is_hosted_fragment(
    mock_anthropic_client: MagicMock,
) -> None:
    """Server-tool argument deltas remain hosted and survive finalization and persistence."""
    client = create_test_anthropic_client(mock_anthropic_client)
    request_state = _AnthropicRequestState()

    server_tool_content = MagicMock()
    server_tool_content.type = "server_tool_use"
    server_tool_content.id = "srvtoolu_abc"
    server_tool_content.name = "web_search"
    server_tool_content.input = {}

    opening = client._parse_contents_from_anthropic([server_tool_content], request_state, streaming=True)
    assert len(opening) == 1
    assert opening[0].type == "function_call"
    assert opening[0].informational_only is True
    assert opening[0].hosted is True
    assert opening[0].additional_properties == {"anthropic": {"server_tool_block": {"type": "server_tool_use"}}}
    assert request_state.active_call_content_type == "server_tool_use"
    assert request_state.active_call_is_function_call is True

    first_delta_content = MagicMock()
    first_delta_content.type = "input_json_delta"
    first_delta_content.partial_json = '{"query": "latest'

    first_delta = client._parse_contents_from_anthropic([first_delta_content], request_state, streaming=True)
    assert len(first_delta) == 1
    assert first_delta[0].call_id == "srvtoolu_abc"
    assert first_delta[0].informational_only is True
    assert first_delta[0].hosted is True
    assert first_delta[0].arguments == '{"query": "latest'

    second_delta_content = MagicMock()
    second_delta_content.type = "input_json_delta"
    second_delta_content.partial_json = ' news"}'

    second_delta = client._parse_contents_from_anthropic([second_delta_content], request_state, streaming=True)
    response = ChatResponse.from_updates([
        ChatResponseUpdate(role="assistant", contents=opening),
        ChatResponseUpdate(contents=first_delta),
        ChatResponseUpdate(contents=second_delta),
    ])

    assert len(response.messages[0].contents) == 1
    finalized_call = response.messages[0].contents[0]
    assert finalized_call.parse_arguments() == {"query": "latest news"}
    assert finalized_call.informational_only is True
    assert finalized_call.hosted is True

    restored = Message.from_dict(response.messages[0].to_dict())
    prepared = client._prepare_messages_for_anthropic([restored])
    assert prepared[0]["content"] == [
        {
            "type": "server_tool_use",
            "id": "srvtoolu_abc",
            "name": "web_search",
            "input": {"query": "latest news"},
        }
    ]


def test_parse_contents_mcp_and_code_execution_input_json_delta_ignored(
    mock_anthropic_client: MagicMock,
) -> None:
    """MCP and code-execution argument deltas do not become generic function calls."""
    client = create_test_anthropic_client(mock_anthropic_client)

    for block_type, name in (("mcp_tool_use", "search_docs"), ("server_tool_use", "code_execution")):
        request_state = _AnthropicRequestState()
        tool_content = MagicMock()
        tool_content.type = block_type
        tool_content.id = "call_abc"
        tool_content.name = name
        tool_content.server_name = "docs"
        tool_content.input = {}
        assert client._parse_contents_from_anthropic([tool_content], request_state, streaming=True)

        delta_content = MagicMock()
        delta_content.type = "input_json_delta"
        delta_content.partial_json = '{"query": "latest news"}'

        result = client._parse_contents_from_anthropic([delta_content], request_state, streaming=True)
        assert result == [], f"input_json_delta after {block_type} {name} should produce no content: {result!r}"


# Stream Processing Tests


def test_process_stream_event_simple(mock_anthropic_client: MagicMock) -> None:
    """Test _process_stream_event with simple mock event."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Test with a basic mock event - the actual implementation will handle real events
    mock_event = MagicMock()
    mock_event.type = "message_stop"

    result = client._process_stream_event(mock_event)

    # message_stop events return None
    assert result is None


def test_streaming_content_uses_explicit_append_mode(mock_anthropic_client: MagicMock) -> None:
    client = create_test_anthropic_client(mock_anthropic_client)
    text_delta = MagicMock()
    text_delta.type = "text_delta"
    text_delta.text = "hello"
    text_delta.citations = None

    contents = client._parse_contents_from_anthropic([text_delta], streaming=True)

    assert len(contents) == 1
    assert contents[0].type == "text"
    assert contents[0].merge_mode == "append"


async def test_inner_get_response(mock_anthropic_client: MagicMock) -> None:
    """Test _inner_get_response method."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create a mock message response
    mock_message = MagicMock(spec=BetaMessage)
    mock_message.id = "msg_test"
    mock_message.model = "claude-3-5-sonnet-20241022"
    mock_message.content = [BetaTextBlock(type="text", text="Hello!")]
    mock_message.usage = BetaUsage(input_tokens=5, output_tokens=3)
    mock_message.stop_reason = "end_turn"

    mock_anthropic_client.beta.messages.create.return_value = mock_message

    messages = [Message(role="user", contents=["Hi"])]
    chat_options = ChatOptions(max_tokens=10)

    with patch("agent_framework_anthropic._chat_client.mark_feature_used") as mark_feature_used:
        response = await client._inner_get_response(  # type: ignore[attr-defined]
            messages=messages, options=chat_options
        )

    mark_feature_used.assert_called_once_with(FeatureIndex.ANTHROPIC)
    assert response is not None
    assert response.response_id == "msg_test"
    assert len(response.messages) == 1


async def test_inner_get_response_ignores_options_stream_non_streaming(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test stream option in options does not conflict in non-streaming mode."""
    client = create_test_anthropic_client(mock_anthropic_client)

    mock_message = MagicMock(spec=BetaMessage)
    mock_message.id = "msg_test"
    mock_message.model = "claude-3-5-sonnet-20241022"
    mock_message.content = [BetaTextBlock(type="text", text="Hello!")]
    mock_message.usage = BetaUsage(input_tokens=5, output_tokens=3)
    mock_message.stop_reason = "end_turn"
    mock_anthropic_client.beta.messages.create.return_value = mock_message

    messages = [Message(role="user", contents=["Hi"])]
    options: dict[str, Any] = {"max_tokens": 10, "stream": True}

    await client._inner_get_response(  # type: ignore[attr-defined]
        messages=messages,
        options=options,
    )

    assert mock_anthropic_client.beta.messages.create.call_count == 1
    assert mock_anthropic_client.beta.messages.create.call_args.kwargs["stream"] is False


async def test_inner_get_response_streaming(mock_anthropic_client: MagicMock) -> None:
    """Test _inner_get_response method with streaming."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock streaming response
    async def mock_stream():
        mock_event = MagicMock()
        mock_event.type = "message_stop"
        yield mock_event

    mock_anthropic_client.beta.messages.create.return_value = mock_stream()

    messages = [Message(role="user", contents=["Hi"])]
    chat_options = ChatOptions(max_tokens=10)

    chunks: list[ChatResponseUpdate] = []
    async for chunk in client._inner_get_response(  # type: ignore[attr-defined, union-attr] # ty: ignore[not-iterable]
        messages=messages, options=chat_options, stream=True
    ):
        if chunk:
            chunks.append(chunk)

    # We should get at least some response (even if empty due to message_stop)
    assert isinstance(chunks, list)


async def test_inner_get_response_ignores_options_stream_streaming(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test stream option in options does not conflict in streaming mode."""
    client = create_test_anthropic_client(mock_anthropic_client)

    async def mock_stream():
        mock_event = MagicMock()
        mock_event.type = "message_stop"
        yield mock_event

    mock_anthropic_client.beta.messages.create.return_value = mock_stream()

    messages = [Message(role="user", contents=["Hi"])]
    options: dict[str, Any] = {"max_tokens": 10, "stream": False}

    async for _ in client._inner_get_response(  # type: ignore[attr-defined, union-attr] # ty: ignore[not-iterable]
        messages=messages,
        options=options,
        stream=True,
    ):
        pass

    assert mock_anthropic_client.beta.messages.create.call_count == 1
    assert mock_anthropic_client.beta.messages.create.call_args.kwargs["stream"] is True


def _anthropic_status_error(
    error_cls: type[anthropic_sdk.APIStatusError], status_code: int, message: str
) -> anthropic_sdk.APIStatusError:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(status_code, request=request, json={"error": {"message": message}})
    return error_cls(message, response=response, body={"error": {"message": message}})


@pytest.mark.parametrize(
    ("sdk_exception", "expected_exception"),
    [
        (_anthropic_status_error(anthropic_sdk.AuthenticationError, 401, "boom"), ChatClientInvalidAuthException),
        (_anthropic_status_error(anthropic_sdk.PermissionDeniedError, 403, "boom"), ChatClientInvalidAuthException),
        (_anthropic_status_error(anthropic_sdk.BadRequestError, 400, "boom"), ChatClientInvalidRequestException),
        (_anthropic_status_error(anthropic_sdk.InternalServerError, 500, "boom"), ChatClientException),
        # Not an anthropic APIError at all (connection reset, timeout, unexpected SDK bug):
        # must still be wrapped so ``except ChatClientException`` callers never see it raw.
        (RuntimeError("connection reset"), ChatClientException),
    ],
)
async def test_inner_get_response_wraps_sdk_errors(
    mock_anthropic_client: MagicMock,
    sdk_exception: Exception,
    expected_exception: type[Exception],
) -> None:
    """Non-streaming _inner_get_response must translate raw Anthropic SDK errors into
    the framework's ChatClientException hierarchy, matching every other provider
    (OpenAI, Mistral, Ollama, Bedrock)."""
    client = create_test_anthropic_client(mock_anthropic_client)
    mock_anthropic_client.beta.messages.create.side_effect = sdk_exception

    messages = [Message(role="user", contents=["Hi"])]
    chat_options = ChatOptions(max_tokens=10)

    with pytest.raises(expected_exception, match="Anthropic"):
        await client._inner_get_response(  # type: ignore[attr-defined]
            messages=messages, options=chat_options
        )


async def test_inner_get_response_streaming_wraps_sdk_errors(mock_anthropic_client: MagicMock) -> None:
    """Streaming _inner_get_response must translate raw Anthropic SDK errors into the
    framework's ChatClientException hierarchy too, both when the create() call fails and
    when the failure happens partway through iterating the stream."""
    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [Message(role="user", contents=["Hi"])]
    chat_options = ChatOptions(max_tokens=10)

    # 1. Failure raised by the create() call itself.
    mock_anthropic_client.beta.messages.create.side_effect = _anthropic_status_error(
        anthropic_sdk.AuthenticationError, 401, "invalid api key"
    )
    with pytest.raises(ChatClientInvalidAuthException, match="Anthropic"):
        async for _ in client._inner_get_response(  # type: ignore[attr-defined, union-attr] # ty: ignore[not-iterable]
            messages=messages, options=chat_options, stream=True
        ):
            pass

    # 2. Failure raised mid-stream, after at least one event has been yielded.
    async def _raise_after_first_event() -> Any:
        event = MagicMock()
        event.type = "message_stop"
        yield event
        raise _anthropic_status_error(anthropic_sdk.PermissionDeniedError, 403, "permission denied")

    mock_anthropic_client.beta.messages.create.side_effect = None
    mock_anthropic_client.beta.messages.create.return_value = _raise_after_first_event()
    with pytest.raises(ChatClientInvalidAuthException, match="Anthropic"):
        async for _ in client._inner_get_response(  # type: ignore[attr-defined, union-attr] # ty: ignore[not-iterable]
            messages=messages, options=chat_options, stream=True
        ):
            pass


def _message_start_event(response_id: str) -> MagicMock:
    event = MagicMock()
    event.type = "message_start"
    event.message.id = response_id
    event.message.role = "assistant"
    event.message.model = "claude-test"
    event.message.content = []
    event.message.stop_reason = None
    event.message.usage = None
    return event


def _tool_start_event(*, block_type: str, call_id: str, name: str, index: int = 0) -> MagicMock:
    event = MagicMock()
    event.type = "content_block_start"
    event.index = index
    event.content_block.type = block_type
    event.content_block.id = call_id
    event.content_block.name = name
    event.content_block.input = {}
    event.content_block.caller = None
    return event


def _content_block_stop_event(index: int = 0) -> MagicMock:
    event = MagicMock()
    event.type = "content_block_stop"
    event.index = index
    return event


def _message_stop_event() -> MagicMock:
    event = MagicMock()
    event.type = "message_stop"
    return event


def _argument_delta_event(partial_json: str) -> MagicMock:
    event = MagicMock()
    event.type = "content_block_delta"
    event.delta.type = "input_json_delta"
    event.delta.partial_json = partial_json
    return event


def _message_delta_event(stop_reason: str) -> MagicMock:
    event = MagicMock()
    event.type = "message_delta"
    event.delta.stop_reason = stop_reason
    event.usage = None
    return event


def _local_tool_message(stop_reason: str) -> MagicMock:
    message = MagicMock(spec=BetaMessage)
    message.id = "msg_local_tool"
    message.model = "claude-test"
    message.content = [
        BetaToolUseBlock(
            type="tool_use",
            id="local-call",
            name="local_tool",
            input={"value": "a"},
        )
    ]
    message.usage = None
    message.stop_reason = stop_reason
    return message


@pytest.mark.parametrize("stop_reason", ["max_tokens", "refusal"])
async def test_non_streaming_local_tool_call_with_invalidating_stop_reason_raises(
    mock_anthropic_client: MagicMock,
    stop_reason: str,
) -> None:
    """Anthropic terminal reasons other than tool_use invalidate local calls even when arguments parse."""
    executions = 0

    @tool(name="local_tool", approval_mode="never_require")
    def local_tool(value: str) -> str:
        nonlocal executions
        executions += 1
        return value

    client = create_test_anthropic_client(mock_anthropic_client)
    mock_anthropic_client.beta.messages.create.return_value = _local_tool_message(stop_reason)

    with pytest.raises(ResponseInvalidatedException, match="Anthropic invalidated"):
        await client.get_response(
            [Message(role="user", contents=["run"])],
            options={"tools": [local_tool], "max_tokens": 64},
        )

    assert executions == 0
    assert mock_anthropic_client.beta.messages.create.call_count == 1


def test_non_streaming_hosted_tool_pause_turn_is_not_invalidated(
    mock_anthropic_client: MagicMock,
) -> None:
    """Hosted server-tool content keeps pause_turn semantics and is not a local invalidation."""
    client = create_test_anthropic_client(mock_anthropic_client)
    message = MagicMock(spec=BetaMessage)
    message.id = "msg_hosted"
    message.model = "claude-test"
    hosted_block = MagicMock()
    hosted_block.type = "server_tool_use"
    hosted_block.id = "hosted-call"
    hosted_block.name = "local_tool"
    hosted_block.input = {"value": "a"}
    message.content = [hosted_block]
    message.usage = None
    message.stop_reason = "pause_turn"

    response = client._process_message(message, {})

    assert response.finish_reason == "pause_turn"
    assert response.messages[0].contents[0].type == "function_call"
    assert response.messages[0].contents[0].informational_only is True
    restored = Message.from_dict(response.messages[0].to_dict())
    prepared = client._prepare_messages_for_anthropic([restored])
    assert prepared[0]["content"][0]["type"] == "server_tool_use"


async def test_valid_streaming_local_tool_call_executes_and_continues(
    mock_anthropic_client: MagicMock,
) -> None:
    """Closed local tool_use streams with message_stop retain the normal function loop."""
    executions: list[str] = []

    @tool(name="local_tool", approval_mode="never_require")
    def local_tool(value: str) -> str:
        executions.append(value)
        return f"found {value}"

    async def local_events() -> Any:
        yield _message_start_event("tool-response")
        yield _tool_start_event(block_type="tool_use", call_id="local-call", name="local_tool")
        yield _argument_delta_event('{"value": "a"}')
        yield _content_block_stop_event()
        yield _message_delta_event("tool_use")
        yield _message_stop_event()

    async def final_events() -> Any:
        yield _message_start_event("final-response")
        text_start = MagicMock()
        text_start.type = "content_block_start"
        text_start.index = 0
        text_start.content_block.type = "text"
        text_start.content_block.text = "done"
        text_start.content_block.citations = None
        yield text_start
        yield _content_block_stop_event()
        yield _message_delta_event("end_turn")
        yield _message_stop_event()

    request_count = 0

    async def create(**kwargs: Any) -> Any:
        nonlocal request_count
        del kwargs
        request_count += 1
        return local_events() if request_count == 1 else final_events()

    client = create_test_anthropic_client(mock_anthropic_client)
    mock_anthropic_client.beta.messages.create.side_effect = create
    stream = client.get_response(
        [Message(role="user", contents=["run"])],
        options={"tools": [local_tool], "max_tokens": 64},
        stream=True,
    )
    updates = [update async for update in stream]
    response = await stream.get_final_response()

    assert executions == ["a"]
    assert request_count == 2
    assert any(content.type == "function_result" for update in updates for content in update.contents)
    assert response.text == "done"


async def test_streaming_parallel_server_tool_use_replays_streamed_input(
    mock_anthropic_client: MagicMock,
) -> None:
    """A mixed streamed turn replays the pending server call with its complete input."""
    executions = 0

    @tool(name="local_value", approval_mode="never_require")
    def local_value() -> str:
        nonlocal executions
        executions += 1
        return "local-ok"

    async def parallel_tool_events() -> Any:
        yield _message_start_event("tool-response")
        yield _tool_start_event(block_type="tool_use", call_id="toolu_local", name="local_value", index=0)
        yield _content_block_stop_event(index=0)
        yield _tool_start_event(block_type="server_tool_use", call_id="srvtoolu_search", name="web_search", index=1)
        yield _argument_delta_event('{"query": "agent framework')
        yield _argument_delta_event(' release"}')
        yield _content_block_stop_event(index=1)
        yield _message_delta_event("tool_use")
        yield _message_stop_event()

    async def final_events() -> Any:
        yield _message_start_event("final-response")
        yield _message_delta_event("end_turn")
        yield _message_stop_event()

    requests: list[dict[str, Any]] = []

    async def create(**kwargs: Any) -> Any:
        requests.append(kwargs)
        return parallel_tool_events() if len(requests) == 1 else final_events()

    client = create_test_anthropic_client(mock_anthropic_client)
    mock_anthropic_client.beta.messages.create.side_effect = create
    stream = client.get_response(
        [Message(role="user", contents=["Call local_value and search the web."])],
        options={"tools": [client.get_web_search_tool(), local_value], "max_tokens": 64},
        stream=True,
    )
    _ = [update async for update in stream]
    await stream.get_final_response()

    assert executions == 1
    assert len(requests) == 2
    replayed_blocks = [
        block
        for message in requests[1]["messages"]
        if isinstance(message["content"], list)
        for block in message["content"]
        if block["type"] in ("tool_use", "server_tool_use", "tool_result")
    ]
    assert [(block["type"], block.get("id") or block.get("tool_use_id")) for block in replayed_blocks] == [
        ("tool_use", "toolu_local"),
        ("server_tool_use", "srvtoolu_search"),
        ("tool_result", "toolu_local"),
    ]
    assert replayed_blocks[1]["input"] == {"query": "agent framework release"}


@pytest.mark.parametrize(
    ("close_block", "stop_reason", "include_message_stop"),
    [
        (True, "max_tokens", True),
        (True, "refusal", True),
        (False, "tool_use", True),
        (True, "tool_use", False),
    ],
    ids=["max_tokens", "refusal", "open_block", "missing_message_stop"],
)
async def test_streaming_local_tool_call_invalid_terminal_sequences_raise(
    mock_anthropic_client: MagicMock,
    close_block: bool,
    stop_reason: str,
    include_message_stop: bool,
) -> None:
    """Local streamed calls require closed blocks, tool_use, and message_stop."""

    async def events() -> Any:
        yield _message_start_event("invalid-response")
        start = _tool_start_event(block_type="tool_use", call_id="local-call", name="local_tool")
        start.content_block.input = {"value": "a"}
        yield start
        if close_block:
            yield _content_block_stop_event()
        yield _message_delta_event(stop_reason)
        if include_message_stop:
            yield _message_stop_event()

    client = create_test_anthropic_client(mock_anthropic_client)
    mock_anthropic_client.beta.messages.create.return_value = events()
    stream = client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["run"])],
        options={"max_tokens": 64},
        stream=True,
    )
    assert isinstance(stream, ResponseStream)
    updates: list[ChatResponseUpdate] = []

    with pytest.raises(ResponseInvalidatedException, match="Anthropic invalidated"):
        async for update in stream:
            updates.append(update)

    assert any(content.type == "function_call" for update in updates for content in update.contents)


async def test_streaming_provider_error_after_local_call_is_wrapped_as_invalidation(
    mock_anthropic_client: MagicMock,
) -> None:
    """A provider failure after local call content preserves the original error as the inner exception."""
    original = RuntimeError("provider stream failed")

    async def events() -> Any:
        yield _message_start_event("invalid-response")
        yield _tool_start_event(block_type="tool_use", call_id="local-call", name="local_tool")
        raise original

    client = create_test_anthropic_client(mock_anthropic_client)
    mock_anthropic_client.beta.messages.create.return_value = events()
    stream = client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["run"])],
        options={"max_tokens": 64},
        stream=True,
    )
    assert isinstance(stream, ResponseStream)

    with pytest.raises(ResponseInvalidatedException) as exc_info:
        async for _ in stream:
            pass

    assert exc_info.value.args[1] is original
    assert exc_info.value.__cause__ is original


async def test_streaming_cancellation_after_local_call_is_not_wrapped(
    mock_anthropic_client: MagicMock,
) -> None:
    """Caller cancellation remains asyncio.CancelledError after local call content."""

    async def events() -> Any:
        yield _message_start_event("cancelled-response")
        yield _tool_start_event(block_type="tool_use", call_id="local-call", name="local_tool")
        raise asyncio.CancelledError

    client = create_test_anthropic_client(mock_anthropic_client)
    mock_anthropic_client.beta.messages.create.return_value = events()
    stream = client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["run"])],
        options={"max_tokens": 64},
        stream=True,
    )
    assert isinstance(stream, ResponseStream)

    with pytest.raises(asyncio.CancelledError):
        async for _ in stream:
            pass


async def test_streaming_hosted_tool_pause_turn_continues(
    mock_anthropic_client: MagicMock,
) -> None:
    """Streaming replays a paused hosted call with its finalized input."""

    @tool(name="local_tool", approval_mode="never_require")
    def local_tool(value: str) -> str:
        return value

    async def paused_events() -> Any:
        yield _message_start_event("hosted-response")
        yield _tool_start_event(block_type="server_tool_use", call_id="hosted-call", name="local_tool")
        yield _argument_delta_event('{"value":')
        yield _argument_delta_event('"a"}')
        yield _content_block_stop_event()
        yield _message_delta_event("pause_turn")
        yield _message_stop_event()

    async def final_events() -> Any:
        yield _message_start_event("final-response")
        text_start = MagicMock()
        text_start.type = "content_block_start"
        text_start.index = 0
        text_start.content_block.type = "text"
        text_start.content_block.text = "done"
        text_start.content_block.citations = None
        yield text_start
        yield _content_block_stop_event()
        yield _message_delta_event("end_turn")
        yield _message_stop_event()

    requests: list[dict[str, Any]] = []
    streams = [paused_events(), final_events()]

    async def create(**kwargs: Any) -> Any:
        requests.append(kwargs)
        return streams[len(requests) - 1]

    client = create_test_anthropic_client(mock_anthropic_client)
    mock_anthropic_client.beta.messages.create.side_effect = create
    stream = client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["run"])],
        options={"tools": [local_tool], "max_tokens": 64},
        stream=True,
    )
    assert isinstance(stream, ResponseStream)

    updates = [update async for update in stream]
    response = await stream.get_final_response()

    assert len(requests) == 2
    assert [message["role"] for message in requests[1]["messages"]] == ["user", "assistant"]
    assert requests[1]["messages"][1]["content"][0] == {
        "type": "server_tool_use",
        "id": "hosted-call",
        "name": "local_tool",
        "input": {"value": "a"},
    }
    assert all(
        content.informational_only and content.hosted
        for update in updates
        for content in update.contents
        if content.type == "function_call"
    )
    hosted_calls = [
        content for message in response.messages for content in message.contents if content.type == "function_call"
    ]
    assert len(hosted_calls) == 1
    assert hosted_calls[0].informational_only is True
    assert hosted_calls[0].parse_arguments() == {"value": "a"}
    assert response.finish_reason == "stop"
    assert response.messages[-1].text == "done"
    restored = Message.from_dict(response.messages[0].to_dict())
    prepared = client._prepare_messages_for_anthropic([restored])
    assert prepared[0]["content"][0]["type"] == "server_tool_use"
    assert prepared[0]["content"][0]["input"] == {"value": "a"}


async def test_concurrent_streams_isolate_tool_state_when_peer_fails(
    mock_anthropic_client: MagicMock,
) -> None:
    """A failing hosted-tool stream must not affect a concurrent local-tool stream."""
    client = create_test_anthropic_client(mock_anthropic_client)

    def run_primary_shell(command: str) -> str:
        return command

    def run_peer_shell(command: str) -> str:
        return command

    primary_tool = client.get_shell_tool(func=run_primary_shell, approval_mode="never_require")
    peer_tool = client.get_shell_tool(func=run_peer_shell, approval_mode="never_require")
    hosted_tool = client.get_mcp_tool(name="hosted-search", url="https://example.com/mcp")
    primary_started = asyncio.Event()
    hosted_started = asyncio.Event()
    hosted_failed = asyncio.Event()

    async def primary_events() -> Any:
        yield _message_start_event("primary-response")
        yield _tool_start_event(block_type="tool_use", call_id="shared-call", name="bash")
        primary_started.set()
        await asyncio.wait_for(hosted_started.wait(), timeout=1)
        yield _argument_delta_event('{"command":')
        await asyncio.wait_for(hosted_failed.wait(), timeout=1)
        yield _argument_delta_event('"pwd"}')
        yield _content_block_stop_event()
        yield _message_delta_event("tool_use")
        yield _message_stop_event()

    async def hosted_events() -> Any:
        await asyncio.wait_for(primary_started.wait(), timeout=1)
        yield _message_start_event("hosted-response")
        yield _tool_start_event(block_type="server_tool_use", call_id="shared-call", name="web_search")
        hosted_started.set()
        yield _argument_delta_event('{"query":"framework"}')
        hosted_failed.set()
        raise RuntimeError("peer stream failed")

    async def create(**kwargs: Any) -> Any:
        if kwargs.get("mcp_servers"):
            return hosted_events()
        return primary_events()

    mock_anthropic_client.beta.messages.create.side_effect = create
    primary_stream = client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["primary"])],
        options={"tools": [primary_tool], "max_tokens": 64},
        stream=True,
    )
    hosted_stream = client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["hosted"])],
        options={"tools": [peer_tool, hosted_tool], "max_tokens": 64},
        stream=True,
    )
    assert isinstance(primary_stream, ResponseStream)
    assert isinstance(hosted_stream, ResponseStream)

    async def consume_primary() -> tuple[list[ChatResponseUpdate], ChatResponse]:
        updates = [update async for update in primary_stream]
        return updates, await primary_stream.get_final_response()

    primary_task = asyncio.create_task(consume_primary())
    hosted_contents: list[Content] = []
    with pytest.raises(ChatClientException, match="Anthropic"):
        async for update in hosted_stream:
            hosted_contents.extend(update.contents)

    primary_updates, primary_response = await asyncio.wait_for(primary_task, timeout=1)
    primary_fragments = [
        content for update in primary_updates for content in update.contents if content.type == "function_call"
    ]
    assert [(content.name, content.call_id, content.arguments) for content in primary_fragments] == [
        (primary_tool.name, "shared-call", {}),
        ("", "shared-call", '{"command":'),
        ("", "shared-call", '"pwd"}'),
    ]
    primary_calls = [
        content
        for message in primary_response.messages
        for content in message.contents
        if content.type == "function_call"
    ]
    assert len(primary_calls) == 1
    assert primary_calls[0].name == primary_tool.name
    assert primary_calls[0].call_id == "shared-call"
    assert primary_calls[0].parse_arguments() == {"command": "pwd"}

    hosted_calls = [content for content in hosted_contents if content.type == "function_call"]
    assert [(content.name, content.call_id, content.arguments) for content in hosted_calls] == [
        ("web_search", "shared-call", {}),
        ("", "shared-call", '{"query":"framework"}'),
    ]
    assert all(content.informational_only and content.hosted for content in hosted_calls)


async def test_concurrent_streams_keep_approval_requests_request_local(
    mock_anthropic_client: MagicMock,
) -> None:
    """Concurrent approval-required shell calls must retain their request's tool identity."""
    client = create_test_anthropic_client(mock_anthropic_client)

    def first_shell(command: str) -> str:
        return command

    def second_shell(command: str) -> str:
        return command

    first_tool = client.get_shell_tool(func=first_shell, approval_mode="always_require")
    second_tool = client.get_shell_tool(func=second_shell, approval_mode="always_require")
    requests_ready = asyncio.Event()
    request_count = 0

    async def approval_events(response_id: str, command: str) -> Any:
        yield _message_start_event(response_id)
        yield _tool_start_event(block_type="tool_use", call_id="shared-approval-call", name="bash")
        yield _argument_delta_event('{"command":')
        yield _argument_delta_event(f'"{command}"}}')
        yield _content_block_stop_event()
        yield _message_delta_event("tool_use")
        yield _message_stop_event()

    async def create(**kwargs: Any) -> Any:
        nonlocal request_count
        prompt = kwargs["messages"][0]["content"][0]["text"]
        request_count += 1
        if request_count == 2:
            requests_ready.set()
        await asyncio.wait_for(requests_ready.wait(), timeout=1)
        return approval_events(f"{prompt}-response", prompt)

    mock_anthropic_client.beta.messages.create.side_effect = create
    first_stream = client.get_response(
        messages=[Message(role="user", contents=["first"])],
        options={"tools": [first_tool], "max_tokens": 64},
        stream=True,
    )
    second_stream = client.get_response(
        messages=[Message(role="user", contents=["second"])],
        options={"tools": [second_tool], "max_tokens": 64},
        stream=True,
    )

    async def consume(
        stream: ResponseStream[ChatResponseUpdate, ChatResponse],
    ) -> tuple[list[ChatResponseUpdate], ChatResponse]:
        updates = [update async for update in stream]
        return updates, await stream.get_final_response()

    (first_updates, first_response), (second_updates, second_response) = await asyncio.gather(
        consume(first_stream), consume(second_stream)
    )

    def assert_request_owned(
        updates: list[ChatResponseUpdate],
        response: ChatResponse,
        expected_tool: FunctionTool,
        expected_command: str,
    ) -> tuple[Content, Content]:
        update_contents = [content for update in updates for content in update.contents]
        named_update_calls = [
            content for content in update_contents if content.type == "function_call" and content.name
        ]
        update_requests = [content for content in update_contents if content.type == "function_approval_request"]
        assert named_update_calls
        assert {content.name for content in named_update_calls} == {expected_tool.name}
        assert len(update_requests) == 1

        response_contents = [content for message in response.messages for content in message.contents]
        response_calls = [content for content in response_contents if content.type == "function_call"]
        response_requests = [content for content in response_contents if content.type == "function_approval_request"]
        assert len(response_calls) == 1
        assert len(response_requests) == 1
        function_call = response_calls[0]
        approval_request = response_requests[0]
        assert function_call.name == expected_tool.name
        assert function_call.call_id == "shared-approval-call"
        assert function_call.parse_arguments() == {"command": expected_command}
        assert approval_request.function_call is not None
        assert approval_request.function_call.name == expected_tool.name
        assert approval_request.function_call.call_id == "shared-approval-call"
        assert approval_request.function_call.parse_arguments() == {"command": expected_command}
        assert approval_request.id == function_call.id
        return function_call, approval_request

    first_call, _ = assert_request_owned(first_updates, first_response, first_tool, "first")
    second_call, _ = assert_request_owned(second_updates, second_response, second_tool, "second")
    assert first_call.id != second_call.id


async def test_concurrent_non_streaming_responses_keep_tool_aliases_request_local(
    mock_anthropic_client: MagicMock,
) -> None:
    """Concurrent non-streaming responses must retain their request's shell alias."""
    client = create_test_anthropic_client(mock_anthropic_client)

    def first_shell(command: str) -> str:
        return command

    def second_shell(command: str) -> str:
        return command

    first_tool = client.get_shell_tool(func=first_shell, approval_mode="never_require")
    second_tool = client.get_shell_tool(func=second_shell, approval_mode="never_require")
    requests_ready = asyncio.Event()
    request_count = 0

    def tool_response(response_id: str, command: str) -> MagicMock:
        message = MagicMock(spec=BetaMessage)
        message.id = response_id
        message.model = "claude-test"
        message.content = [
            BetaToolUseBlock(
                type="tool_use",
                id="shared-non-stream-call",
                name="bash",
                input={"command": command},
            )
        ]
        message.usage = None
        message.stop_reason = "tool_use"
        return message

    async def create(**kwargs: Any) -> Any:
        nonlocal request_count
        prompt = kwargs["messages"][0]["content"][0]["text"]
        request_count += 1
        if request_count == 2:
            requests_ready.set()
        await asyncio.wait_for(requests_ready.wait(), timeout=1)
        return tool_response(f"{prompt}-response", prompt)

    async def get_response(prompt: str, function_tool: FunctionTool) -> ChatResponse:
        response = client._inner_get_response(  # type: ignore[attr-defined]
            messages=[Message(role="user", contents=[prompt])],
            options={"tools": [function_tool], "max_tokens": 64},
        )
        assert not isinstance(response, ResponseStream)
        return await response

    mock_anthropic_client.beta.messages.create.side_effect = create
    first_response, second_response = await asyncio.gather(
        get_response("first", first_tool),
        get_response("second", second_tool),
    )

    def assert_response_owned(response: ChatResponse, expected_tool: FunctionTool, command: str) -> None:
        calls = [
            content for message in response.messages for content in message.contents if content.type == "function_call"
        ]
        assert len(calls) == 1
        assert calls[0].name == expected_tool.name
        assert calls[0].call_id == "shared-non-stream-call"
        assert calls[0].parse_arguments() == {"command": command}

    assert_response_owned(first_response, first_tool, "first")
    assert_response_owned(second_response, second_tool, "second")


def test_process_stream_event_message_start_sets_assistant_role(mock_anthropic_client: MagicMock) -> None:
    """Test that message_start streaming event sets role='assistant'.

    This is critical: without role='assistant', _process_update cannot detect
    a role boundary between a prior tool message and the new assistant turn,
    causing tool_use blocks to collapse into a user-role message and triggering
    Anthropic's '`tool_use` blocks can only be in `assistant` messages' error.
    """
    client = create_test_anthropic_client(mock_anthropic_client)

    mock_event = MagicMock()
    mock_event.type = "message_start"
    mock_event.message.id = "msg_abc"
    mock_event.message.role = "assistant"
    mock_event.message.model = "claude-3-5-sonnet-20241022"
    mock_event.message.content = []
    mock_event.message.stop_reason = None
    mock_event.message.usage = None

    result = client._process_stream_event(mock_event)

    assert result is not None
    assert result.role == "assistant"


def _usage_message_start_event(
    *,
    input_tokens: int,
    output_tokens: int,
    cache_creation_input_tokens: int | None = None,
    cache_read_input_tokens: int | None = None,
) -> MagicMock:
    event = MagicMock()
    event.type = "message_start"
    event.message.id = "msg_usage"
    event.message.role = "assistant"
    event.message.model = "claude-3-5-sonnet-20241022"
    event.message.content = []
    event.message.stop_reason = None
    event.message.usage = BetaUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_input_tokens=cache_creation_input_tokens,
        cache_read_input_tokens=cache_read_input_tokens,
    )
    return event


def _usage_message_delta_event(*, output_tokens: int, input_tokens: int | None = None) -> MagicMock:
    event = MagicMock()
    event.type = "message_delta"
    event.usage = BetaMessageDeltaUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_input_tokens=None,
        cache_read_input_tokens=None,
    )
    event.delta.stop_reason = "end_turn"
    return event


def test_streaming_usage_not_double_counted(mock_anthropic_client: MagicMock) -> None:
    """message_start's seed usage must not be summed onto message_delta's cumulative total.

    Anthropic reports cumulative usage on message_delta (per their streaming docs), while
    message_start carries an output_tokens=1 seed. ChatResponse.from_updates sums every
    usage Content, which used to inflate output_token_count by the seed — 26 when the API
    reported 25.
    """
    client = create_test_anthropic_client(mock_anthropic_client)
    emitted: dict[str, int] = {}
    updates = [
        u
        for u in (
            client._process_stream_event(_usage_message_start_event(input_tokens=10, output_tokens=1), emitted),
            client._process_stream_event(_usage_message_delta_event(output_tokens=25), emitted),
        )
        if u is not None
    ]

    response = ChatResponse.from_updates(updates)

    assert all(
        content.merge_mode == "append" for update in updates for content in update.contents if content.type == "usage"
    )
    assert response.usage_details is not None
    assert response.usage_details["output_token_count"] == 25
    assert response.usage_details["input_token_count"] == 10


def test_streaming_usage_delta_input_not_double_counted(mock_anthropic_client: MagicMock) -> None:
    """When message_delta also reports cumulative input tokens, the input must not double.

    Server-tool turns report cumulative input_tokens on message_delta; summing them onto
    message_start's input snapshot double-counted the prompt. The final input_token_count
    should equal the last cumulative value message_delta reports.
    """
    client = create_test_anthropic_client(mock_anthropic_client)
    emitted: dict[str, int] = {}
    updates = [
        u
        for u in (
            client._process_stream_event(_usage_message_start_event(input_tokens=10, output_tokens=1), emitted),
            client._process_stream_event(_usage_message_delta_event(input_tokens=12, output_tokens=25), emitted),
        )
        if u is not None
    ]

    response = ChatResponse.from_updates(updates)

    assert response.usage_details is not None
    assert response.usage_details["output_token_count"] == 25
    assert response.usage_details["input_token_count"] == 12


def test_streaming_usage_preserves_cache_tokens_across_delta(mock_anthropic_client: MagicMock) -> None:
    """message_delta omitting cache_* must keep cache tokens in input_token_count.

    Anthropic often reports cache_creation/cache_read only on message_start. A later
    message_delta with a higher input_tokens and omitted cache fields must still include
    the last-seen cache components so incremental conversion reconstructs
    input + cache_creation + cache_read (e.g. 120+20+30=170), not bare input (120).
    """
    client = create_test_anthropic_client(mock_anthropic_client)
    emitted: dict[str, int] = {}
    raw_carry: dict[str, int] = {}
    updates = [
        u
        for u in (
            client._process_stream_event(
                _usage_message_start_event(
                    input_tokens=100,
                    output_tokens=1,
                    cache_creation_input_tokens=20,
                    cache_read_input_tokens=30,
                ),
                emitted,
                raw_usage_carry=raw_carry,
            ),
            client._process_stream_event(
                _usage_message_delta_event(input_tokens=120, output_tokens=25),
                emitted,
                raw_usage_carry=raw_carry,
            ),
        )
        if u is not None
    ]

    response = ChatResponse.from_updates(updates)

    assert response.usage_details is not None
    assert response.usage_details["output_token_count"] == 25
    assert response.usage_details["input_token_count"] == 170
    assert response.usage_details["cache_creation_input_token_count"] == 20
    assert response.usage_details["cache_read_input_token_count"] == 30


def test_process_stream_event_message_start_role_prevents_tool_use_collapse() -> None:
    """Regression test: tool_use blocks must not end up in a user-role message.

    Simulates two consecutive streaming tool-call iterations:
      Iteration 1: assistant emits tool_use → framework appends tool result (role=tool)
      Iteration 2: assistant starts a new message_start → must create a NEW message

    Without role='assistant' on the message_start update, _process_update sees
    update.role=None (falsy) and appends to the last message (role='tool'),
    producing {"role": "user", "content": [tool_result, tool_use]} which
    Anthropic rejects with HTTP 400.
    """
    from agent_framework import ChatResponse, ChatResponseUpdate, Content, Message

    # Simulate what the streaming tool loop produces after iteration 1:
    # an existing 'tool' message is the last in the response
    existing_tool_message = Message(
        role="tool",
        contents=[Content.from_function_result(call_id="call_1", result="some result")],
    )

    response = ChatResponse(messages=[existing_tool_message])

    # Now simulate the message_start update from iteration 2 — WITH role set
    message_start_update = ChatResponseUpdate(
        role="assistant",
        response_id="msg_iter2",
    )

    # Simulate a content_block_start carrying a tool_use — no role on this one (correct)
    tool_use_update = ChatResponseUpdate(
        contents=[
            Content.from_function_call(
                call_id="call_2",
                name="get_weather",
                arguments={"location": "NYC"},
            )
        ],
    )

    # Apply updates exactly as from_updates / _process_update would
    from agent_framework._types import _process_update

    _process_update(response, message_start_update)
    _process_update(response, tool_use_update)

    # Must have TWO messages: the original tool message + a new assistant message
    assert len(response.messages) == 2, "tool_use from iteration 2 collapsed into the tool message from iteration 1"
    assert response.messages[0].role == "tool"
    assert response.messages[1].role == "assistant"

    # The assistant message must contain the tool_use, not the tool result
    assert response.messages[1].contents[0].type == "function_call"
    assert response.messages[1].contents[0].call_id == "call_2"


def test_process_stream_event_message_start_without_role_reproduces_bug() -> None:
    """Documents the original bug: missing role causes tool_use to collapse into tool message.

    This test demonstrates WHY the fix (adding role='assistant') was necessary.
    It intentionally reproduces the broken behavior when role is absent.
    """
    from agent_framework import ChatResponse, ChatResponseUpdate, Content, Message
    from agent_framework._types import _process_update

    existing_tool_message = Message(
        role="tool",
        contents=[Content.from_function_result(call_id="call_1", result="some result")],
    )
    response = ChatResponse(messages=[existing_tool_message])

    # message_start WITHOUT role (the original broken state)
    message_start_update = ChatResponseUpdate(
        role=None,
        response_id="msg_iter2",
    )
    tool_use_update = ChatResponseUpdate(
        contents=[
            Content.from_function_call(
                call_id="call_2",
                name="get_weather",
                arguments={"location": "NYC"},
            )
        ],
    )

    _process_update(response, message_start_update)
    _process_update(response, tool_use_update)

    # BUG: only 1 message — tool_use collapsed into the tool message
    assert len(response.messages) == 1, "Expected bug: should still be 1 message without the fix"
    # The single message has role='tool' but contains a function_call — invalid for Anthropic API
    assert response.messages[0].role == "tool"
    has_function_call = any(c.type == "function_call" for c in response.messages[0].contents)
    assert has_function_call, "Expected bug: function_call leaked into tool message"


async def test_agent_continues_anthropic_pause_turn() -> None:
    """A paused server turn is replayed with the same tools until Anthropic completes it."""
    requests: list[dict[str, Any]] = []
    responses = [
        BetaMessage(
            id="msg_paused",
            content=[BetaTextBlock(type="text", text="Still researching.")],
            model="claude-test",
            role="assistant",
            stop_reason="pause_turn",
            type="message",
            usage=BetaUsage(input_tokens=10, output_tokens=2),
        ),
        BetaMessage(
            id="msg_finished",
            content=[BetaTextBlock(type="text", text="Finished.")],
            model="claude-test",
            role="assistant",
            stop_reason="end_turn",
            type="message",
            usage=BetaUsage(input_tokens=12, output_tokens=3),
        ),
    ]

    async def create(**kwargs: Any) -> BetaMessage:
        requests.append(kwargs)
        return responses[len(requests) - 1]

    transport = MagicMock()
    transport.base_url = "https://example.invalid"
    transport.beta.messages.create = create
    client = AnthropicClient(anthropic_client=transport, model="claude-test")
    agent = client.as_agent(
        tools=[client.get_web_search_tool()],
        default_options={"max_tokens": 64},
    )

    async with agent:
        response = await agent.run("Research this topic.")

    assert len(requests) == 2
    assert requests[1]["tools"] == requests[0]["tools"]
    assert [message["role"] for message in requests[1]["messages"]] == ["user", "assistant"]
    assert requests[1]["messages"][1]["content"] == [{"type": "text", "text": "Still researching."}]
    assert response.finish_reason == "stop"
    assert [message.text for message in response.messages] == ["Still researching.", "Finished."]
    assert response.usage_details == {
        "input_token_count": 22,
        "output_token_count": 5,
    }


async def test_streaming_pause_turn_preserves_message_boundaries_for_structured_output(
    mock_anthropic_client: MagicMock,
) -> None:
    """Paused text and the final structured answer remain separate provider messages."""

    class StructuredPauseResult(BaseModel):
        answer: str

    async def turn_events(response_id: str, text: str, stop_reason: str) -> Any:
        yield _message_start_event(response_id)
        text_start = MagicMock()
        text_start.type = "content_block_start"
        text_start.index = 0
        text_start.content_block.type = "text"
        text_start.content_block.text = text
        text_start.content_block.citations = None
        yield text_start
        yield _content_block_stop_event()
        yield _message_delta_event(stop_reason)
        yield _message_stop_event()

    streams = [
        turn_events("msg_paused", "Still researching.", "pause_turn"),
        turn_events("msg_finished", '{"answer": "done"}', "end_turn"),
    ]
    mock_anthropic_client.beta.messages.create.side_effect = lambda **_: streams.pop(0)
    client = create_test_anthropic_client(mock_anthropic_client)
    stream = client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["Research this topic."])],
        options=ChatOptions[StructuredPauseResult](
            max_tokens=64,
            response_format=StructuredPauseResult,
        ),
        stream=True,
    )
    assert isinstance(stream, ResponseStream)

    _ = [update async for update in stream]
    response = await stream.get_final_response()

    assert [message.message_id for message in response.messages] == ["msg_paused", "msg_finished"]
    assert [message.text for message in response.messages] == [
        "Still researching.",
        '{"answer": "done"}',
    ]
    assert response.value == StructuredPauseResult(answer="done")


async def test_streaming_pause_turn_separates_reused_server_tool_call_ids(
    mock_anthropic_client: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reused call IDs in separate paused turns do not merge their arguments."""
    monkeypatch.setattr("agent_framework_anthropic._chat_client._MAX_PAUSE_TURN_CONTINUATIONS", 1)

    async def turn_events(response_id: str, query: str) -> Any:
        yield _message_start_event(response_id)
        yield _tool_start_event(
            block_type="server_tool_use",
            call_id="srvtoolu_reused",
            name="web_search",
        )
        yield _argument_delta_event(f'{{"query": "{query}"}}')
        yield _content_block_stop_event()
        yield _message_delta_event("pause_turn")
        yield _message_stop_event()

    streams = [
        turn_events("msg_first", "first query"),
        turn_events("msg_second", "second query"),
    ]
    mock_anthropic_client.beta.messages.create.side_effect = lambda **_: streams.pop(0)
    client = create_test_anthropic_client(mock_anthropic_client)
    stream = client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["Search twice."])],
        options={"tools": [client.get_web_search_tool()], "max_tokens": 64},
        stream=True,
    )
    assert isinstance(stream, ResponseStream)

    _ = [update async for update in stream]
    response = await stream.get_final_response()

    assert [message.message_id for message in response.messages] == ["msg_first", "msg_second"]
    calls = [message.contents[0] for message in response.messages]
    assert [call.call_id for call in calls] == ["srvtoolu_reused", "srvtoolu_reused"]
    assert [call.parse_arguments() for call in calls] == [
        {"query": "first query"},
        {"query": "second query"},
    ]


async def test_non_streaming_code_execution_pause_turn_is_not_auto_continued(
    mock_anthropic_client: MagicMock,
) -> None:
    """Code-execution content returns pause_turn when native replay is unavailable."""
    code_call = MagicMock()
    code_call.type = "server_tool_use"
    code_call.id = "srvtoolu_code"
    code_call.name = "code_execution"
    code_call.input = {"code": "print('done')"}
    code_result_content = MagicMock()
    code_result_content.stdout = "done"
    code_result_content.stderr = None
    code_result_content.content = []
    code_result = MagicMock()
    code_result.type = "code_execution_tool_result"
    code_result.tool_use_id = "srvtoolu_code"
    code_result.content = code_result_content
    message = MagicMock(spec=BetaMessage)
    message.id = "msg_code_pause"
    message.model = "claude-test"
    message.content = [code_call, code_result]
    message.usage = BetaUsage(input_tokens=1, output_tokens=1)
    message.stop_reason = "pause_turn"
    mock_anthropic_client.beta.messages.create.return_value = message
    client = create_test_anthropic_client(mock_anthropic_client)

    response = await client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["Run code."])],
        options={"tools": [client.get_code_interpreter_tool()], "max_tokens": 64},
    )

    assert mock_anthropic_client.beta.messages.create.call_count == 1
    assert response.finish_reason == "pause_turn"
    assert [content.type for content in response.messages[0].contents] == [
        "code_interpreter_tool_call",
        "code_interpreter_tool_result",
    ]


async def test_streaming_code_execution_pause_turn_is_not_auto_continued(
    mock_anthropic_client: MagicMock,
) -> None:
    """Streaming code-execution pauses remain caller-visible without lossy replay."""

    async def events() -> Any:
        yield _message_start_event("msg_code_pause")
        start = _tool_start_event(
            block_type="server_tool_use",
            call_id="srvtoolu_code",
            name="code_execution",
        )
        start.content_block.input = {"code": "print('done')"}
        yield start
        yield _content_block_stop_event()
        yield _message_delta_event("pause_turn")
        yield _message_stop_event()

    mock_anthropic_client.beta.messages.create.return_value = events()
    client = create_test_anthropic_client(mock_anthropic_client)
    stream = client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["Run code."])],
        options={"tools": [client.get_code_interpreter_tool()], "max_tokens": 64},
        stream=True,
    )
    assert isinstance(stream, ResponseStream)

    _ = [update async for update in stream]
    response = await stream.get_final_response()

    assert mock_anthropic_client.beta.messages.create.call_count == 1
    assert response.finish_reason == "pause_turn"
    assert response.messages[0].message_id == "msg_code_pause"
    assert response.messages[0].contents[0].type == "code_interpreter_tool_call"


async def test_streaming_mcp_pause_turn_is_not_auto_continued(
    mock_anthropic_client: MagicMock,
) -> None:
    """Streamed MCP arguments are not replayed until their deltas are preserved."""

    async def events() -> Any:
        yield _message_start_event("msg_mcp_pause")
        start = _tool_start_event(
            block_type="mcp_tool_use",
            call_id="mcp_call",
            name="search_docs",
        )
        start.content_block.server_name = "docs"
        yield start
        yield _argument_delta_event('{"query": "latest docs"}')
        yield _content_block_stop_event()
        yield _message_delta_event("pause_turn")
        yield _message_stop_event()

    mock_anthropic_client.beta.messages.create.return_value = events()
    client = create_test_anthropic_client(mock_anthropic_client)
    stream = client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["Search docs."])],
        options={
            "tools": [client.get_mcp_tool(name="docs", url="https://example.com/mcp")],
            "max_tokens": 64,
        },
        stream=True,
    )
    assert isinstance(stream, ResponseStream)

    _ = [update async for update in stream]
    response = await stream.get_final_response()

    assert mock_anthropic_client.beta.messages.create.call_count == 1
    assert response.finish_reason == "pause_turn"
    assert response.messages[0].contents[0].type == "mcp_server_tool_call"
    assert response.messages[0].contents[0].parse_arguments() == {}


async def test_non_streaming_redacted_thinking_pause_turn_continues(
    mock_anthropic_client: MagicMock,
) -> None:
    """Redacted reasoning is replayed faithfully, so a paused turn is continued."""
    paused = BetaMessage(
        id="msg_redacted_pause",
        content=[
            BetaRedactedThinkingBlock(type="redacted_thinking", data="opaque"),
            BetaTextBlock(type="text", text="Still working."),
        ],
        model="claude-test",
        role="assistant",
        stop_reason="pause_turn",
        type="message",
        usage=BetaUsage(input_tokens=1, output_tokens=1),
    )
    finished = BetaMessage(
        id="msg_finished",
        content=[BetaTextBlock(type="text", text="Finished.")],
        model="claude-test",
        role="assistant",
        stop_reason="end_turn",
        type="message",
        usage=BetaUsage(input_tokens=2, output_tokens=1),
    )
    requests: list[dict[str, Any]] = []

    async def create(**kwargs: Any) -> BetaMessage:
        requests.append(kwargs)
        return [paused, finished][len(requests) - 1]

    mock_anthropic_client.beta.messages.create.side_effect = create
    client = create_test_anthropic_client(mock_anthropic_client)

    response = await client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["Think carefully."])],
        options={"max_tokens": 64},
    )

    assert len(requests) == 2
    assert requests[1]["messages"][1]["content"] == [
        {"type": "redacted_thinking", "data": "opaque"},
        {"type": "text", "text": "Still working."},
    ]
    assert response.finish_reason == "stop"
    assert [message.text for message in response.messages] == ["Still working.", "Finished."]


async def test_streaming_redacted_thinking_pause_turn_continues(
    mock_anthropic_client: MagicMock,
) -> None:
    """Streaming keeps redacted reasoning replayable, so a paused turn is continued."""

    async def paused_events() -> Any:
        yield _message_start_event("msg_redacted_pause")
        redacted_start = MagicMock()
        redacted_start.type = "content_block_start"
        redacted_start.index = 0
        redacted_start.content_block = BetaRedactedThinkingBlock(type="redacted_thinking", data="opaque")
        yield redacted_start
        yield _content_block_stop_event(index=0)
        text_start = MagicMock()
        text_start.type = "content_block_start"
        text_start.index = 1
        text_start.content_block.type = "text"
        text_start.content_block.text = "Still working."
        text_start.content_block.citations = None
        yield text_start
        yield _content_block_stop_event(index=1)
        yield _message_delta_event("pause_turn")
        yield _message_stop_event()

    async def final_events() -> Any:
        yield _message_start_event("msg_finished")
        text_start = MagicMock()
        text_start.type = "content_block_start"
        text_start.index = 0
        text_start.content_block.type = "text"
        text_start.content_block.text = "Finished."
        text_start.content_block.citations = None
        yield text_start
        yield _content_block_stop_event(index=0)
        yield _message_delta_event("end_turn")
        yield _message_stop_event()

    requests: list[dict[str, Any]] = []
    streams = [paused_events(), final_events()]

    async def create(**kwargs: Any) -> Any:
        requests.append(kwargs)
        return streams[len(requests) - 1]

    mock_anthropic_client.beta.messages.create.side_effect = create
    client = create_test_anthropic_client(mock_anthropic_client)
    stream = client._inner_get_response(  # type: ignore[attr-defined]
        messages=[Message(role="user", contents=["Think carefully."])],
        options={"max_tokens": 64},
        stream=True,
    )
    assert isinstance(stream, ResponseStream)

    _ = [update async for update in stream]
    response = await stream.get_final_response()

    assert len(requests) == 2
    assert requests[1]["messages"][1]["content"] == [
        {"type": "redacted_thinking", "data": "opaque"},
        {"type": "text", "text": "Still working."},
    ]
    assert response.finish_reason == "stop"
    assert [message.text for message in response.messages] == ["Still working.", "Finished."]


async def test_anthropic_pause_turn_limit_preserves_finish_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bounded continuation returns pause_turn instead of reporting successful completion."""
    monkeypatch.setattr("agent_framework_anthropic._chat_client._MAX_PAUSE_TURN_CONTINUATIONS", 1)
    requests: list[dict[str, Any]] = []

    async def create(**kwargs: Any) -> BetaMessage:
        requests.append(kwargs)
        return BetaMessage(
            id=f"msg_paused_{len(requests)}",
            content=[BetaTextBlock(type="text", text=f"Paused {len(requests)}.")],
            model="claude-test",
            role="assistant",
            stop_reason="pause_turn",
            type="message",
            usage=BetaUsage(input_tokens=1, output_tokens=1),
        )

    transport = MagicMock()
    transport.base_url = "https://example.invalid"
    transport.beta.messages.create = create
    client = AnthropicClient(anthropic_client=transport, model="claude-test")
    agent = client.as_agent(
        tools=[client.get_web_search_tool()],
        default_options={"max_tokens": 64},
    )

    async with agent:
        response = await agent.run("Research this topic.")

    assert len(requests) == 2
    assert response.finish_reason == "pause_turn"
    assert [message.text for message in response.messages] == ["Paused 1.", "Paused 2."]


@pytest.mark.filterwarnings("ignore::agent_framework._feature_stage.ExperimentalWarning")
async def test_agent_file_history_replays_server_tool_transcript_end_to_end(tmp_path: Path) -> None:
    """Public agent APIs preserve a mixed server/local tool transcript through file history."""
    first_requests: list[dict[str, Any]] = []
    local_executions = 0

    @tool(name="local_value", approval_mode="never_require")
    def local_value() -> str:
        nonlocal local_executions
        local_executions += 1
        return "local-ok"

    first_responses = [
        BetaMessage(
            id="msg_mixed_tools",
            content=[
                BetaServerToolUseBlock(
                    type="server_tool_use",
                    id="srvtoolu_search",
                    name="web_search",
                    input={"query": "Microsoft Agent Framework"},
                ),
                BetaToolUseBlock(
                    type="tool_use",
                    id="toolu_local",
                    name="local_value",
                    input={},
                ),
            ],
            model="claude-test",
            role="assistant",
            stop_reason="tool_use",
            type="message",
            usage=BetaUsage(input_tokens=1, output_tokens=1),
        ),
        BetaMessage(
            id="msg_server_result",
            content=[
                BetaWebSearchToolResultBlock(
                    type="web_search_tool_result",
                    tool_use_id="srvtoolu_search",
                    content=[
                        BetaWebSearchResultBlock(
                            type="web_search_result",
                            url="https://github.com/microsoft/agent-framework",
                            title="Microsoft Agent Framework",
                            encrypted_content="opaque-search-state",
                            page_age=None,
                        )
                    ],
                ),
                BetaTextBlock(type="text", text="first turn complete"),
            ],
            model="claude-test",
            role="assistant",
            stop_reason="end_turn",
            type="message",
            usage=BetaUsage(input_tokens=1, output_tokens=1),
        ),
    ]

    async def create_first_response(**kwargs: Any) -> BetaMessage:
        first_requests.append(kwargs)
        return first_responses[len(first_requests) - 1]

    first_transport = MagicMock()
    first_transport.base_url = "https://example.invalid"
    first_transport.beta.messages.create = create_first_response
    first_history = FileHistoryProvider(tmp_path)
    first_client = AnthropicClient(anthropic_client=first_transport, model="claude-test")
    first_agent = first_client.as_agent(
        tools=[first_client.get_web_search_tool(), local_value],
        context_providers=[first_history],
        default_options={"max_tokens": 64},
    )
    session_id = "anthropic-server-tool-history"

    async with first_agent:
        first_response = await first_agent.run(
            "Search for Agent Framework and call local_value.",
            session=first_agent.create_session(session_id=session_id),
        )

    assert "first turn complete" in first_response.text
    assert local_executions == 1
    assert len(first_requests) == 2
    continuation_messages = first_requests[1]["messages"]
    assert [message["role"] for message in continuation_messages] == ["user", "assistant", "user"]
    assert [block["type"] for block in continuation_messages[1]["content"]] == [
        "server_tool_use",
        "tool_use",
    ]
    assert continuation_messages[2]["content"][0]["tool_use_id"] == "toolu_local"

    persisted = await first_history.get_messages(session_id)
    persisted_types = [content.type for message in persisted for content in message.contents]
    assert persisted_types.count("function_call") == 2
    assert "function_result" in persisted_types

    replay_requests: list[dict[str, Any]] = []

    async def create_replay_response(**kwargs: Any) -> BetaMessage:
        replay_requests.append(kwargs)
        return BetaMessage(
            id="msg_replay",
            content=[BetaTextBlock(type="text", text="history replay complete")],
            model="claude-test",
            role="assistant",
            stop_reason="end_turn",
            type="message",
            usage=BetaUsage(input_tokens=1, output_tokens=1),
        )

    replay_transport = MagicMock()
    replay_transport.base_url = "https://example.invalid"
    replay_transport.beta.messages.create = create_replay_response
    replay_history = FileHistoryProvider(tmp_path)
    replay_client = AnthropicClient(anthropic_client=replay_transport, model="claude-test")
    replay_agent = replay_client.as_agent(
        tools=[replay_client.get_web_search_tool(), local_value],
        context_providers=[replay_history],
        default_options={"max_tokens": 64},
    )

    async with replay_agent:
        replay_response = await replay_agent.run(
            "Use the prior result and reply briefly.",
            session=replay_agent.create_session(session_id=session_id),
        )

    assert replay_response.text == "history replay complete"
    assert local_executions == 1
    assert len(replay_requests) == 1
    replayed_messages = replay_requests[0]["messages"]
    server_call_message = next(
        message
        for message in replayed_messages
        if isinstance(message["content"], list)
        and any(block["type"] == "server_tool_use" for block in message["content"])
    )
    server_result_message = next(
        message
        for message in replayed_messages
        if isinstance(message["content"], list)
        and any(block["type"] == "web_search_tool_result" for block in message["content"])
    )
    local_result_message = next(
        message
        for message in replayed_messages
        if isinstance(message["content"], list) and any(block["type"] == "tool_result" for block in message["content"])
    )

    assert server_call_message["role"] == "assistant"
    assert server_result_message["role"] == "assistant"
    assert local_result_message["role"] == "user"
    search_result = next(
        block for block in server_result_message["content"] if block["type"] == "web_search_tool_result"
    )
    assert search_result["content"][0]["encrypted_content"] == "opaque-search-state"


# Integration Tests


@tool(approval_mode="never_require")
def get_weather(
    location: Annotated[str, Field(description="The location to get the weather for.")],
) -> str:
    """Get the weather for a location."""
    return f"The weather in {location} is sunny and 72°F"


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_anthropic_integration_tests_disabled
async def test_anthropic_client_integration_basic_chat() -> None:
    """Integration test for basic chat completion."""
    client = AnthropicClient()

    messages = [Message(role="user", contents=["Say 'Hello, World!' and nothing else."])]

    response = await client.get_response(messages=messages, options={"max_tokens": 50})

    assert response is not None
    assert len(response.messages) > 0
    assert response.messages[0].role == "assistant"
    assert len(response.messages[0].text) > 0
    assert response.usage_details is not None


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_anthropic_integration_tests_disabled
async def test_anthropic_client_integration_streaming_chat() -> None:
    """Integration test for streaming chat completion."""
    client = AnthropicClient()

    messages = [Message(role="user", contents=["Count from 1 to 5."])]

    chunks = []
    async for chunk in client.get_response(messages=messages, stream=True, options={"max_tokens": 50}):
        chunks.append(chunk)

    assert len(chunks) > 0
    assert any(chunk.contents for chunk in chunks)


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_anthropic_integration_tests_disabled
async def test_anthropic_client_integration_function_calling() -> None:
    """Integration test for function calling."""
    client = AnthropicClient()

    messages = [Message(role="user", contents=["What's the weather in San Francisco?"])]
    tools = [get_weather]

    response = await client.get_response(
        messages=messages,
        options={"tools": tools, "max_tokens": 100},
    )

    assert response is not None
    # Should contain function call
    has_function_call = any(content.type == "function_call" for msg in response.messages for content in msg.contents)
    assert has_function_call


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_anthropic_integration_tests_disabled
async def test_anthropic_client_integration_hosted_tools() -> None:
    """Integration test for hosted tools."""
    import anthropic

    client = AnthropicClient()

    messages = [Message(role="user", contents=["What tools do you have available?"])]
    tools = [
        AnthropicClient.get_web_search_tool(),
        AnthropicClient.get_code_interpreter_tool(),
        AnthropicClient.get_mcp_tool(
            name="example-mcp",
            url="https://learn.microsoft.com/api/mcp",
        ),
    ]

    try:
        response = await client.get_response(
            messages=messages,
            options={"tools": tools, "max_tokens": 100},
        )
    except (
        anthropic.BadRequestError,
        anthropic.InternalServerError,
        anthropic.APIConnectionError,
        anthropic.APITimeoutError,
    ) as e:
        pytest.skip(f"Upstream MCP server unavailable: {e}")

    assert response is not None
    assert response.text is not None


@pytest.mark.flaky
@pytest.mark.integration
@pytest.mark.filterwarnings("ignore::agent_framework._feature_stage.ExperimentalWarning")
@skip_if_anthropic_integration_tests_disabled
async def test_anthropic_client_integration_file_history_replays_web_search(tmp_path: Path) -> None:
    """A fresh real-service agent can replay a persisted Anthropic web-search transcript."""
    session_id = "anthropic-web-search-history-integration"
    tools = [AnthropicClient.get_web_search_tool()]
    first_history = FileHistoryProvider(tmp_path)
    first_client = AnthropicClient()
    first_agent = first_client.as_agent(
        tools=tools,
        context_providers=[first_history],
        default_options={
            "max_tokens": 512,
            "tool_choice": {"mode": "required", "required_function_name": "web_search"},
        },
    )

    async with first_agent:
        first_response = await first_agent.run(
            "Use web_search exactly once to find the official GitHub repository for Microsoft Agent Framework. "
            "Return the repository URL.",
            session=first_agent.create_session(session_id=session_id),
        )

    assert first_response.text
    persisted = await first_history.get_messages(session_id)
    server_blocks = [
        content.additional_properties.get("anthropic", {}).get("server_tool_block", {})
        for message in persisted
        for content in message.contents
        if content.type in {"function_call", "function_result"}
    ]
    assert any(block.get("type") == "server_tool_use" for block in server_blocks)
    assert any(block.get("type") == "web_search_tool_result" for block in server_blocks)

    replay_history = FileHistoryProvider(tmp_path)
    replay_client = AnthropicClient()
    replay_agent = replay_client.as_agent(
        tools=tools,
        context_providers=[replay_history],
        default_options={"max_tokens": 128},
    )

    async with replay_agent:
        replay_response = await replay_agent.run(
            "Do not search again. From the prior result, reply with only the repository URL.",
            session=replay_agent.create_session(session_id=session_id),
            options={"tool_choice": "none"},
        )

    assert "github.com/microsoft/agent-framework" in replay_response.text.lower()


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_anthropic_integration_tests_disabled
async def test_anthropic_client_integration_with_system_message() -> None:
    """Integration test with system message."""
    client = AnthropicClient()

    messages = [
        Message(role="system", contents=["You are a pirate. Always respond like a pirate."]),
        Message(role="user", contents=["Hello!"]),
    ]

    response = await client.get_response(messages=messages, options={"max_tokens": 50})

    assert response is not None
    assert len(response.messages) > 0


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_anthropic_integration_tests_disabled
async def test_anthropic_client_integration_temperature_control() -> None:
    """Integration test with temperature control."""
    client = AnthropicClient()

    messages = [Message(role="user", contents=["Say hello."])]

    response = await client.get_response(
        messages=messages,
        options={"max_tokens": 20, "temperature": 0.0},
    )

    assert response is not None
    assert response.messages[0].text is not None


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_anthropic_integration_tests_disabled
async def test_anthropic_client_integration_ordering() -> None:
    """Integration test with ordering."""
    client = AnthropicClient()

    messages = [
        Message(role="user", contents=["Say hello."]),
        Message(role="user", contents=["Then say goodbye."]),
        Message(role="assistant", contents=["Thank you for chatting!"]),
        Message(role="assistant", contents=["Let me know if I can help."]),
        Message(role="user", contents=["Just testing things."]),
    ]

    response = await client.get_response(messages=messages)

    assert response is not None
    assert response.messages[0].text is not None


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_anthropic_integration_tests_disabled
async def test_anthropic_client_integration_images() -> None:
    """Integration test with images."""
    client = AnthropicClient()

    # get a image from the assets folder
    image_path = Path(__file__).parent / "assets" / "sample_image.jpg"
    with open(image_path, "rb") as img_file:  # noqa [ASYNC230]
        image_bytes = img_file.read()

    messages = [
        Message(
            role="user",
            contents=[
                Content.from_text(text="Describe this image"),
                Content.from_data(media_type="image/jpeg", data=image_bytes),
            ],
        ),
    ]

    response = await client.get_response(messages=messages)

    assert response is not None
    assert response.messages[0].text is not None
    text = response.messages[0].text.lower()
    assert re.search(r"\b(house|home|building|cottage|mansion|villa)\b", text)


# Response Format Tests


def test_prepare_response_format_openai_style(mock_anthropic_client: MagicMock) -> None:
    """Test response_format with OpenAI-style json_schema."""
    client = create_test_anthropic_client(mock_anthropic_client)

    response_format = {
        "json_schema": {
            "schema": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
            }
        }
    }

    result = client._prepare_response_format(response_format)

    assert result["type"] == "json_schema"
    assert result["schema"]["additionalProperties"] is False
    assert result["schema"]["properties"]["name"]["type"] == "string"


def test_prepare_response_format_does_not_modify_caller_schema(mock_anthropic_client: MagicMock) -> None:
    """The caller's schema dict keeps its own additionalProperties for later requests."""
    client = create_test_anthropic_client(mock_anthropic_client)

    schema = {"type": "object", "properties": {"name": {"type": "string"}}, "additionalProperties": True}
    response_format = {"json_schema": {"schema": schema}}

    result = client._prepare_response_format(response_format)

    assert result["schema"]["additionalProperties"] is False
    assert schema["additionalProperties"] is True


def test_prepare_response_format_direct_schema(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test response_format with direct schema key."""
    client = create_test_anthropic_client(mock_anthropic_client)

    response_format = {
        "schema": {
            "type": "object",
            "properties": {"value": {"type": "number"}},
        }
    }

    result = client._prepare_response_format(response_format)

    assert result["type"] == "json_schema"
    assert result["schema"]["additionalProperties"] is False
    assert result["schema"]["properties"]["value"]["type"] == "number"


def test_prepare_response_format_raw_schema(mock_anthropic_client: MagicMock) -> None:
    """Test response_format with raw schema dict."""
    client = create_test_anthropic_client(mock_anthropic_client)

    response_format = {
        "type": "object",
        "properties": {"count": {"type": "integer"}},
    }

    result = client._prepare_response_format(response_format)

    assert result["type"] == "json_schema"
    assert result["schema"]["additionalProperties"] is False
    assert result["schema"]["properties"]["count"]["type"] == "integer"


def test_prepare_response_format_pydantic_model(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test response_format with Pydantic BaseModel."""
    client = create_test_anthropic_client(mock_anthropic_client)

    class TestModel(BaseModel):
        name: str
        age: int

    result = client._prepare_response_format(TestModel)

    assert result["type"] == "json_schema"
    assert result["schema"]["additionalProperties"] is False
    assert "properties" in result["schema"]


def test_prepare_response_format_nested_pydantic_model(mock_anthropic_client: MagicMock) -> None:
    """Nested models in $defs also get additionalProperties: false, which Anthropic requires."""
    client = create_test_anthropic_client(mock_anthropic_client)

    class Address(BaseModel):
        city: str

    class Person(BaseModel):
        name: str
        address: Address
        previous_addresses: list[Address]

    result = client._prepare_response_format(Person)

    assert result["schema"]["additionalProperties"] is False
    assert result["schema"]["$defs"]["Address"]["additionalProperties"] is False


def test_prepare_response_format_nested_dict_schema(mock_anthropic_client: MagicMock) -> None:
    """Nested objects in a dict schema get additionalProperties: false; field names and the caller's dict do not."""
    client = create_test_anthropic_client(mock_anthropic_client)

    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "properties": {"type": "object", "properties": {"color": {"type": "string"}}},
            "tags": {"type": "array", "items": {"type": "object", "properties": {"label": {"type": "string"}}}},
        },
    }

    result = client._prepare_response_format({"schema": schema})

    fields = result["schema"]["properties"]
    assert "additionalProperties" not in fields
    assert fields["properties"]["additionalProperties"] is False
    assert fields["tags"]["items"]["additionalProperties"] is False
    assert "additionalProperties" not in schema["properties"]["properties"]


def test_prepare_response_format_nested_map_schema(mock_anthropic_client: MagicMock) -> None:
    """A map field (dict[str, str]) gets additionalProperties: false, the only value Anthropic supports."""
    client = create_test_anthropic_client(mock_anthropic_client)

    class Labels(BaseModel):
        values: dict[str, str]

    result = client._prepare_response_format(Labels)

    assert result["schema"]["properties"]["values"]["additionalProperties"] is False


@pytest.mark.parametrize("extra", [{}, {"additionalProperties": True}])
def test_prepare_response_format_nullable_nested_object(
    mock_anthropic_client: MagicMock, extra: dict[str, Any]
) -> None:
    """A nested object that may also be null (type ["object", "null"]) gets additionalProperties: false too."""
    client = create_test_anthropic_client(mock_anthropic_client)

    response_format = {"type": "object", "properties": {"meta": {"type": ["object", "null"], **extra}}}

    result = client._prepare_response_format(response_format)

    assert result["schema"]["properties"]["meta"]["additionalProperties"] is False


def test_prepare_response_format_keeps_constraint_only_fragments_open(mock_anthropic_client: MagicMock) -> None:
    """An allOf fragment without a type only adds constraints, so it is not closed; its object still is."""
    client = create_test_anthropic_client(mock_anthropic_client)

    class Contact(BaseModel):
        model_config = ConfigDict(json_schema_extra={"allOf": [{"properties": {"email": {"pattern": "@"}}}]})

        name: str
        email: str

    class Person(BaseModel):
        contact: Contact

    dict_format = {"schema": {"type": "object", "properties": {"contact": Contact.model_json_schema()}}}

    from_model = client._prepare_response_format(Person)["schema"]["$defs"]["Contact"]
    from_dict = client._prepare_response_format(dict_format)["schema"]["properties"]["contact"]

    for contact in (from_model, from_dict):
        assert contact["additionalProperties"] is False
        assert "additionalProperties" not in contact["allOf"][0]


async def test_prepare_options_uses_output_config_for_response_format(
    mock_anthropic_client: MagicMock,
) -> None:
    """``response_format`` is forwarded as GA ``output_config.format`` (not the deprecated ``output_format``).

    The deprecated ``output_format`` parameter, gated by the
    ``structured-outputs-2025-11-13`` beta flag, produced concatenated /
    malformed JSON when combined with tools. The GA ``output_config`` shape
    works correctly with tools, so we emit that and no longer set the beta
    flag.
    """

    class StructuredOut(BaseModel):
        answer: str

    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [Message(role="user", contents=["Hello"])]
    chat_options = ChatOptions[StructuredOut](max_tokens=100, response_format=StructuredOut)

    run_options = client._prepare_options(messages, chat_options)

    assert "output_format" not in run_options
    assert "output_config" in run_options
    fmt = run_options["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["schema"]["additionalProperties"] is False
    assert "answer" in fmt["schema"]["properties"]
    # The deprecated structured-outputs beta flag is no longer needed on the
    # GA path and must not leak into ``betas``.
    assert "structured-outputs-2025-11-13" not in run_options["betas"]


async def test_prepare_options_preserves_caller_supplied_output_config_effort(
    mock_anthropic_client: MagicMock,
) -> None:
    """A caller-supplied ``output_config.effort`` (e.g. adaptive thinking) survives the format merge."""

    class StructuredOut(BaseModel):
        answer: str

    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [Message(role="user", contents=["Hello"])]
    # ``output_config`` is provider-specific; pass it through additional kwargs
    # the way a caller would when configuring adaptive thinking.
    run_options = client._prepare_options(
        messages,
        ChatOptions[StructuredOut](max_tokens=100, response_format=StructuredOut),
        output_config={"effort": "high"},
    )

    output_config = run_options["output_config"]
    assert output_config["effort"] == "high"
    assert output_config["format"]["type"] == "json_schema"
    assert "answer" in output_config["format"]["schema"]["properties"]


async def test_prepare_options_no_response_format_omits_output_config(
    mock_anthropic_client: MagicMock,
) -> None:
    """Without ``response_format``, no ``output_config`` is added implicitly."""
    client = create_test_anthropic_client(mock_anthropic_client)
    messages = [Message(role="user", contents=["Hello"])]
    run_options = client._prepare_options(messages, ChatOptions(max_tokens=100))

    assert "output_config" not in run_options
    assert "output_format" not in run_options


# Message Preparation Tests


def test_prepare_message_with_image_data(mock_anthropic_client: MagicMock) -> None:
    """Test preparing messages with base64-encoded image data."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create message with image data content
    message = Message(
        role="user",
        contents=[Content.from_data(media_type="image/png", data=VALID_PNG_BASE64)],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "user"
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "image"
    assert result["content"][0]["source"]["type"] == "base64"
    assert result["content"][0]["source"]["media_type"] == "image/png"


def test_prepare_message_with_image_uri(mock_anthropic_client: MagicMock) -> None:
    """Test preparing messages with image URI."""
    client = create_test_anthropic_client(mock_anthropic_client)

    message = Message(
        role="user",
        contents=[Content.from_uri(uri="https://example.com/image.jpg", media_type="image/jpeg")],
    )

    result = client._prepare_message_for_anthropic(message)

    assert result["role"] == "user"
    assert len(result["content"]) == 1
    assert result["content"][0]["type"] == "image"
    assert result["content"][0]["source"]["type"] == "url"
    assert result["content"][0]["source"]["url"] == "https://example.com/image.jpg"


def test_prepare_message_with_unsupported_data_type(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test preparing messages with unsupported data content type."""
    client = create_test_anthropic_client(mock_anthropic_client)

    message = Message(
        role="user",
        contents=[Content.from_data(media_type="application/pdf", data=b"PDF data")],
    )

    result = client._prepare_message_for_anthropic(message)

    # PDF should be ignored
    assert result["role"] == "user"
    assert len(result["content"]) == 0


def test_prepare_message_with_unsupported_uri_type(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test preparing messages with unsupported URI content type."""
    client = create_test_anthropic_client(mock_anthropic_client)

    message = Message(
        role="user",
        contents=[Content.from_uri(uri="https://example.com/video.mp4", media_type="video/mp4")],
    )

    result = client._prepare_message_for_anthropic(message)

    # Video should be ignored
    assert result["role"] == "user"
    assert len(result["content"]) == 0


# Content Parsing Tests


def test_parse_contents_mcp_tool_use(mock_anthropic_client: MagicMock) -> None:
    """Test parsing MCP tool use content."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock MCP tool use block
    mock_block = MagicMock()
    mock_block.type = "mcp_tool_use"
    mock_block.id = "call_123"
    mock_block.name = "test_tool"
    mock_block.input = {"arg": "value"}

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "mcp_server_tool_call"


def test_parse_contents_code_execution_tool(mock_anthropic_client: MagicMock) -> None:
    """Test parsing code execution tool use."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock code execution tool use block
    mock_block = MagicMock()
    mock_block.type = "tool_use"
    mock_block.id = "call_456"
    mock_block.name = "code_execution_tool"
    mock_block.input = "print('hello')"

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "code_interpreter_tool_call"


def test_parse_contents_mcp_tool_result_list_content(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing MCP tool result with list content."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock MCP tool result with list content
    mock_text_block = MagicMock()
    mock_text_block.type = "text"
    mock_text_block.text = "Result text"

    mock_block = MagicMock()
    mock_block.type = "mcp_tool_result"
    mock_block.tool_use_id = "call_123"
    mock_block.content = [mock_text_block]

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "mcp_server_tool_result"


def test_parse_contents_mcp_tool_result_string_content(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing MCP tool result with string content."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock MCP tool result with string content
    mock_block = MagicMock()
    mock_block.type = "mcp_tool_result"
    mock_block.tool_use_id = "call_123"
    mock_block.content = "Simple string result"

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "mcp_server_tool_result"


def test_parse_contents_mcp_tool_result_bytes_content(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing MCP tool result with bytes content."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock MCP tool result with bytes content
    mock_block = MagicMock()
    mock_block.type = "mcp_tool_result"
    mock_block.tool_use_id = "call_123"
    mock_block.content = b"Binary data"

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "mcp_server_tool_result"


def test_parse_contents_mcp_tool_result_object_content(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing MCP tool result with object content."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock MCP tool result with object content
    mock_content_obj = MagicMock()
    mock_content_obj.type = "text"
    mock_content_obj.text = "Object content"

    mock_block = MagicMock()
    mock_block.type = "mcp_tool_result"
    mock_block.tool_use_id = "call_123"
    mock_block.content = mock_content_obj

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "mcp_server_tool_result"


@pytest.mark.parametrize(
    ("block_type", "call_id", "block_content", "expected_content"),
    [
        (
            "web_search_tool_result",
            "srvtoolu_search",
            [
                BetaWebSearchResultBlock(
                    type="web_search_result",
                    url="https://example.com",
                    title="Example",
                    encrypted_content="opaque",
                    page_age="today",
                )
            ],
            [
                {
                    "encrypted_content": "opaque",
                    "page_age": "today",
                    "title": "Example",
                    "type": "web_search_result",
                    "url": "https://example.com",
                }
            ],
        ),
        (
            "web_fetch_tool_result",
            "srvtoolu_fetch",
            {
                "type": "web_fetch_result",
                "url": "https://example.com",
                "content": {
                    "type": "document",
                    "source": {
                        "type": "text",
                        "media_type": "text/plain",
                        "data": "Example",
                    },
                },
            },
            {
                "type": "web_fetch_result",
                "url": "https://example.com",
                "content": {
                    "type": "document",
                    "source": {
                        "type": "text",
                        "media_type": "text/plain",
                        "data": "Example",
                    },
                },
            },
        ),
    ],
)
def test_server_tool_result_survives_message_round_trip(
    mock_anthropic_client: MagicMock,
    block_type: str,
    call_id: str,
    block_content: Any,
    expected_content: Any,
) -> None:
    """Server-tool results retain their native type and structured content after persistence."""
    client = create_test_anthropic_client(mock_anthropic_client)

    mock_block = MagicMock()
    mock_block.type = block_type
    mock_block.tool_use_id = call_id
    mock_block.content = block_content
    mock_block.caller = {"type": "direct"}

    parsed = client._parse_contents_from_anthropic([mock_block])
    restored = Message.from_dict(Message(role="assistant", contents=parsed).to_dict())
    replay = client._prepare_message_groups_for_anthropic(restored)

    assert len(parsed) == 1
    assert parsed[0].type == "function_result"
    assert replay == [
        {
            "role": "assistant",
            "content": [
                {
                    "type": block_type,
                    "tool_use_id": call_id,
                    "content": expected_content,
                    "caller": {"type": "direct"},
                }
            ],
        }
    ]


# MCP Tool Configuration Tests


def test_get_mcp_tool_with_allowed_tools() -> None:
    """Test get_mcp_tool with allowed_tools parameter."""
    result = AnthropicClient.get_mcp_tool(
        name="Test Server",
        url="https://example.com/mcp",
        allowed_tools=["tool1", "tool2"],
    )

    assert result["type"] == "mcp"
    assert result["server_label"] == "Test_Server"
    assert result["server_url"] == "https://example.com/mcp"
    assert result["allowed_tools"] == ["tool1", "tool2"]


def test_get_mcp_tool_without_allowed_tools() -> None:
    """Test get_mcp_tool without allowed_tools parameter."""
    result = AnthropicClient.get_mcp_tool(name="Test Server", url="https://example.com/mcp")

    assert result["type"] == "mcp"
    assert result["server_label"] == "Test_Server"
    assert result["server_url"] == "https://example.com/mcp"
    assert "allowed_tools" not in result


def test_prepare_tools_mcp_with_allowed_tools(mock_anthropic_client: MagicMock) -> None:
    """Test MCP tool with allowed_tools configuration."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]

    mcp_tool = {
        "type": "mcp",
        "server_label": "test_server",
        "server_url": "https://example.com/mcp",
        "allowed_tools": ["tool1", "tool2"],
    }

    options = {"tools": [mcp_tool]}

    result = client._prepare_options(messages, options)

    assert "mcp_servers" in result
    assert len(result["mcp_servers"]) == 1
    assert result["mcp_servers"][0]["tool_configuration"]["allowed_tools"] == [
        "tool1",
        "tool2",
    ]


# Tool Choice Mode Tests


def test_tool_choice_auto_with_allow_multiple(mock_anthropic_client: MagicMock) -> None:
    """Test tool_choice auto mode with allow_multiple=False."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]

    @tool(approval_mode="never_require")
    def test_func() -> str:
        """Test function."""
        return "test"

    options = {
        "tools": [test_func],
        "tool_choice": "auto",
        "allow_multiple_tool_calls": False,
    }

    result = client._prepare_options(messages, options)

    assert result["tool_choice"]["type"] == "auto"
    assert result["tool_choice"]["disable_parallel_tool_use"] is True


def test_tool_choice_required_any(mock_anthropic_client: MagicMock) -> None:
    """Test tool_choice required mode without specific function."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]

    @tool(approval_mode="never_require")
    def test_func() -> str:
        """Test function."""
        return "test"

    options = {"tools": [test_func], "tool_choice": "required"}

    result = client._prepare_options(messages, options)

    assert result["tool_choice"]["type"] == "any"


def test_tool_choice_required_specific_function(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test tool_choice required mode with specific function."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]

    @tool(approval_mode="never_require")
    def test_func() -> str:
        """Test function."""
        return "test"

    options = {
        "tools": [test_func],
        "tool_choice": {"mode": "required", "required_function_name": "test_func"},
    }

    result = client._prepare_options(messages, options)

    assert result["tool_choice"]["type"] == "tool"
    assert result["tool_choice"]["name"] == "test_func"


def test_tool_choice_none(mock_anthropic_client: MagicMock) -> None:
    """Test tool_choice none mode."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]

    @tool(approval_mode="never_require")
    def test_func() -> str:
        """Test function."""
        return "test"

    options = {"tools": [test_func], "tool_choice": "none"}

    result = client._prepare_options(messages, options)

    assert result["tool_choice"]["type"] == "none"


def test_tool_choice_required_allows_parallel_use(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test tool choice required mode with allow_multiple=True."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]

    @tool(approval_mode="never_require")
    def test_func() -> str:
        """Test function."""
        return "test"

    options = {
        "tools": [test_func],
        "tool_choice": "required",
        "allow_multiple_tool_calls": True,
    }

    # This tests line 739: setting disable_parallel_tool_use in required mode
    result = client._prepare_options(messages, options)

    assert result["tool_choice"]["type"] == "any"
    assert result["tool_choice"]["disable_parallel_tool_use"] is False


# Options Preparation Tests


def test_prepare_options_with_instructions(mock_anthropic_client: MagicMock) -> None:
    """Test prepare_options with instructions parameter."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]
    options = {"instructions": "You are a helpful assistant"}

    result = client._prepare_options(messages, options)

    # Instructions should be prepended as system message
    assert result["model"] == "claude-3-5-sonnet-20241022"
    assert result["max_tokens"] == 1024
    assert result["system"] == "You are a helpful assistant"
    assert result["messages"] == [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}]


def test_prepare_options_missing_model(mock_anthropic_client: MagicMock) -> None:
    """Test prepare_options raises error when model is missing."""
    client = create_test_anthropic_client(mock_anthropic_client)
    client.model = ""  # Set empty model

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]
    options: dict[str, Any] = {}

    try:
        client._prepare_options(messages, options)
        raise AssertionError("Expected ValueError")
    except ValueError as e:
        assert "model must be a non-empty string" in str(e)


def test_prepare_options_translates_model_option(mock_anthropic_client: MagicMock) -> None:
    """Test prepare_options translates model to model for runtime option compatibility."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]

    result = client._prepare_options(messages, {"model": "claude-3-5-sonnet-20241022"})

    assert result["model"] == "claude-3-5-sonnet-20241022"
    assert "model_id" not in result


def test_prepare_options_translates_model_kwarg(mock_anthropic_client: MagicMock) -> None:
    """Test prepare_options translates model passed as a direct keyword argument."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]

    result = client._prepare_options(messages, {}, model="claude-3-5-sonnet-20241022")

    assert result["model"] == "claude-3-5-sonnet-20241022"
    assert "model_id" not in result


def test_prepare_options_with_user_metadata(mock_anthropic_client: MagicMock) -> None:
    """Test prepare_options maps user to metadata.user_id."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]
    options = {"user": "user123"}

    result = client._prepare_options(messages, options)

    assert "user" not in result
    assert result["metadata"]["user_id"] == "user123"


def test_prepare_options_user_metadata_no_override(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test user option doesn't override existing user_id in metadata."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]
    options = {"user": "user123", "metadata": {"user_id": "existing_user"}}

    result = client._prepare_options(messages, options)

    # Existing user_id should be preserved
    assert result["metadata"]["user_id"] == "existing_user"


def test_prepare_options_user_does_not_mutate_caller_metadata(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test mapping user to metadata.user_id leaves the caller's metadata dict untouched."""
    client = create_test_anthropic_client(mock_anthropic_client)

    messages = [Message(role="user", contents=[Content.from_text("Hello")])]
    metadata = {"trace": "t1"}

    first = client._prepare_options(messages, {"user": "alice", "metadata": metadata})
    second = client._prepare_options(messages, {"user": "bob", "metadata": metadata})

    assert metadata == {"trace": "t1"}
    assert first["metadata"] == {"trace": "t1", "user_id": "alice"}
    assert second["metadata"] == {"trace": "t1", "user_id": "bob"}


def test_process_stream_event_message_stop(mock_anthropic_client: MagicMock) -> None:
    """Test processing message_stop event."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # message_stop events don't produce output
    mock_event = MagicMock()
    mock_event.type = "message_stop"

    result = client._process_stream_event(mock_event)

    assert result is None


def test_parse_usage_with_cache_tokens(mock_anthropic_client: MagicMock) -> None:
    """Test parsing usage with cache creation and read tokens."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock usage with cache tokens
    mock_usage = MagicMock()
    mock_usage.input_tokens = 100
    mock_usage.output_tokens = 50
    mock_usage.cache_creation_input_tokens = 20
    mock_usage.cache_read_input_tokens = 30

    result = client._parse_usage_from_anthropic(mock_usage)

    assert result is not None
    result_dict = cast("dict[str, Any]", result)
    assert result["output_token_count"] == 50
    # 100 input + 20 cache_creation + 30 cache_read
    assert result["input_token_count"] == 150
    assert result_dict["anthropic.cache_creation_input_tokens"] == 20
    assert result_dict["anthropic.cache_read_input_tokens"] == 30
    assert result["cache_creation_input_token_count"] == 20
    assert result["cache_read_input_token_count"] == 30


def test_parse_usage_preserves_zero_cache_tokens(mock_anthropic_client: MagicMock) -> None:
    """Test parsing usage preserves zero-valued mapped cache tokens."""
    client = create_test_anthropic_client(mock_anthropic_client)

    mock_usage = MagicMock()
    mock_usage.input_tokens = 100
    mock_usage.output_tokens = 50
    mock_usage.cache_creation_input_tokens = 0
    mock_usage.cache_read_input_tokens = 0

    result = client._parse_usage_from_anthropic(mock_usage)

    assert result is not None
    result_dict = cast("dict[str, Any]", result)
    assert result_dict["anthropic.cache_creation_input_tokens"] == 0
    assert result["cache_creation_input_token_count"] == 0
    assert result_dict["anthropic.cache_read_input_tokens"] == 0
    assert result["cache_read_input_token_count"] == 0


# Code Execution Result Tests


def test_parse_code_execution_result_with_error(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing code execution result with error."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock code execution result with error
    from anthropic.types.beta.beta_code_execution_tool_result_error import (
        BetaCodeExecutionToolResultError,
    )

    mock_block = MagicMock()
    mock_block.type = "code_execution_tool_result"
    mock_block.tool_use_id = "call_code1"
    mock_block.content = BetaCodeExecutionToolResultError(
        type="code_execution_tool_result_error", error_code="execution_time_exceeded"
    )

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "code_interpreter_tool_result"


def test_parse_code_execution_result_with_stdout(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing code execution result with stdout."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock code execution result with stdout
    mock_content = MagicMock()
    mock_content.stdout = "Hello, world!"
    mock_content.stderr = None
    mock_content.content = []

    mock_block = MagicMock()
    mock_block.type = "code_execution_tool_result"
    mock_block.tool_use_id = "call_code2"
    mock_block.content = mock_content

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "code_interpreter_tool_result"


def test_parse_code_execution_result_with_stderr(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing code execution result with stderr."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock code execution result with stderr
    mock_content = MagicMock()
    mock_content.stdout = None
    mock_content.stderr = "Warning message"
    mock_content.content = []

    mock_block = MagicMock()
    mock_block.type = "code_execution_tool_result"
    mock_block.tool_use_id = "call_code3"
    mock_block.content = mock_content

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "code_interpreter_tool_result"


def test_parse_code_execution_result_with_files(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing code execution result with file outputs."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock file output
    mock_file = MagicMock()
    mock_file.file_id = "file_123"

    # Create mock code execution result with files
    mock_content = MagicMock()
    mock_content.stdout = None
    mock_content.stderr = None
    mock_content.content = [mock_file]

    mock_block = MagicMock()
    mock_block.type = "code_execution_tool_result"
    mock_block.tool_use_id = "call_code4"
    mock_block.content = mock_content

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "code_interpreter_tool_result"


# Bash Execution Result Tests


def test_parse_bash_execution_result_with_stdout(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing bash execution result with stdout."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock bash execution result with stdout
    mock_content = MagicMock()
    mock_content.stdout = "Output text"
    mock_content.stderr = None
    mock_content.return_code = 0
    mock_content.content = []

    mock_block = MagicMock()
    mock_block.type = "bash_code_execution_tool_result"
    mock_block.tool_use_id = "call_bash2"
    mock_block.content = mock_content

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "shell_tool_result"
    assert result[0].call_id == "call_bash2"
    assert result[0].outputs is not None
    assert len(result[0].outputs) == 1
    assert result[0].outputs[0].type == "shell_command_output"
    assert result[0].outputs[0].stdout == "Output text"
    assert result[0].outputs[0].exit_code == 0
    assert result[0].outputs[0].timed_out is False


def test_parse_bash_execution_result_with_stderr(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing bash execution result with stderr."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock bash execution result with stderr
    mock_content = MagicMock()
    mock_content.stdout = None
    mock_content.stderr = "Error output"
    mock_content.return_code = 1
    mock_content.content = []

    mock_block = MagicMock()
    mock_block.type = "bash_code_execution_tool_result"
    mock_block.tool_use_id = "call_bash3"
    mock_block.content = mock_content

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "shell_tool_result"
    assert result[0].call_id == "call_bash3"
    assert result[0].outputs is not None
    assert result[0].outputs[0].type == "shell_command_output"
    assert result[0].outputs[0].stderr == "Error output"
    assert result[0].outputs[0].exit_code == 1


def test_parse_bash_execution_result_with_error(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing bash execution error produces shell_tool_result with error info."""
    from anthropic.types.beta.beta_bash_code_execution_tool_result_error import (
        BetaBashCodeExecutionToolResultError,
    )

    client = create_test_anthropic_client(mock_anthropic_client)

    mock_error = MagicMock(spec=BetaBashCodeExecutionToolResultError)
    mock_error.error_code = "execution_time_exceeded"

    mock_block = MagicMock()
    mock_block.type = "bash_code_execution_tool_result"
    mock_block.tool_use_id = "call_bash_err"
    mock_block.content = mock_error

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "shell_tool_result"
    assert result[0].outputs is not None
    assert result[0].outputs[0].type == "shell_command_output"
    assert result[0].outputs[0].stderr == "execution_time_exceeded"
    assert result[0].outputs[0].timed_out is True


# Text Editor Result Tests


def test_parse_text_editor_result_error(mock_anthropic_client: MagicMock) -> None:
    """Test parsing text editor result with error."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock text editor result with error
    mock_content = MagicMock()
    mock_content.type = "text_editor_code_execution_tool_result_error"
    mock_content.error = "File not found"

    mock_block = MagicMock()
    mock_block.type = "text_editor_code_execution_tool_result"
    mock_block.tool_use_id = "call_editor1"
    mock_block.content = mock_content

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "function_result"


def test_parse_text_editor_result_view(mock_anthropic_client: MagicMock) -> None:
    """Test parsing text editor view result."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock text editor view result
    mock_content = MagicMock()
    mock_content.type = "text_editor_code_execution_view_result"
    mock_content.content = "File content"
    mock_content.start_line = 10
    mock_content.num_lines = 5

    mock_block = MagicMock()
    mock_block.type = "text_editor_code_execution_tool_result"
    mock_block.tool_use_id = "call_editor2"
    mock_block.content = mock_content

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "function_result"


def test_parse_text_editor_result_str_replace(mock_anthropic_client: MagicMock) -> None:
    """Test parsing text editor string replace result."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock text editor str_replace result
    mock_content = MagicMock()
    mock_content.type = "text_editor_code_execution_str_replace_result"
    mock_content.old_start = 5
    mock_content.old_lines = 3
    mock_content.new_start = 5
    mock_content.new_lines = 4
    mock_content.lines = ["line1", "line2", "line3", "line4"]

    mock_block = MagicMock()
    mock_block.type = "text_editor_code_execution_tool_result"
    mock_block.tool_use_id = "call_editor3"
    mock_block.content = mock_content

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "function_result"


def test_parse_text_editor_result_file_create(mock_anthropic_client: MagicMock) -> None:
    """Test parsing text editor file create result."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock text editor create result
    mock_content = MagicMock()
    mock_content.type = "text_editor_code_execution_create_result"
    mock_content.is_file_update = False

    mock_block = MagicMock()
    mock_block.type = "text_editor_code_execution_tool_result"
    mock_block.tool_use_id = "call_editor4"
    mock_block.content = mock_content

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "function_result"


# Thinking Block Tests


def test_parse_thinking_block(mock_anthropic_client: MagicMock) -> None:
    """Test parsing thinking content block."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock thinking block
    mock_block = MagicMock()
    mock_block.type = "thinking"
    mock_block.thinking = "Let me think about this..."
    mock_block.signature = "sig_abc123"

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "text_reasoning"
    assert result[0].protected_data == "sig_abc123"


def test_parse_thinking_delta_block(mock_anthropic_client: MagicMock) -> None:
    """Test parsing thinking delta content block."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock thinking delta block
    mock_block = MagicMock()
    mock_block.type = "thinking_delta"
    mock_block.thinking = "more thinking..."

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "text_reasoning"


def test_parse_signature_delta_block(mock_anthropic_client: MagicMock) -> None:
    """Test parsing signature delta content block."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock signature delta block
    mock_block = MagicMock()
    mock_block.type = "signature_delta"
    mock_block.signature = "sig_xyz789"

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "text_reasoning"
    assert result[0].text is None
    assert result[0].protected_data == "sig_xyz789"


# Citation Tests


def test_parse_citations_char_location(mock_anthropic_client: MagicMock) -> None:
    """Test parsing citations with char_location."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock text block with citations
    mock_citation = MagicMock()
    mock_citation.type = "char_location"
    mock_citation.title = "Source Title"
    mock_citation.cited_text = "Citation snippet"
    mock_citation.start_char_index = 0
    mock_citation.end_char_index = 10
    mock_citation.file_id = None

    mock_block = MagicMock()
    mock_block.type = "text"
    mock_block.text = "Text with citation"
    mock_block.citations = [mock_citation]

    result = client._parse_citations_from_anthropic(mock_block)

    assert result is not None
    assert len(result) > 0


def test_parse_citations_page_location(mock_anthropic_client: MagicMock) -> None:
    """Test parsing citations with page_location."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock citation with page location
    mock_citation = MagicMock()
    mock_citation.type = "page_location"
    mock_citation.document_title = "Document Title"
    mock_citation.cited_text = "Cited text from page"
    mock_citation.start_page_number = 1
    mock_citation.end_page_number = 3
    mock_citation.file_id = None

    mock_block = MagicMock()
    mock_block.type = "text"
    mock_block.text = "Text with page citation"
    mock_block.citations = [mock_citation]

    result = client._parse_citations_from_anthropic(mock_block)

    assert result is not None
    assert len(result) > 0


def test_parse_citations_content_block_location(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing citations with content_block_location."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock citation with content block location
    mock_citation = MagicMock()
    mock_citation.type = "content_block_location"
    mock_citation.document_title = "Document Title"
    mock_citation.cited_text = "Cited text from content blocks"
    mock_citation.start_block_index = 0
    mock_citation.end_block_index = 2
    mock_citation.file_id = None

    mock_block = MagicMock()
    mock_block.type = "text"
    mock_block.text = "Text with block citation"
    mock_block.citations = [mock_citation]

    result = client._parse_citations_from_anthropic(mock_block)

    assert result is not None
    assert len(result) > 0


def test_parse_citations_web_search_location(mock_anthropic_client: MagicMock) -> None:
    """Test parsing citations with web_search_result_location."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock citation with web search location
    mock_citation = MagicMock()
    mock_citation.type = "web_search_result_location"
    mock_citation.title = "Search Result"
    mock_citation.cited_text = "Cited text from search"
    mock_citation.url = "https://example.com"
    mock_citation.file_id = None

    mock_block = MagicMock()
    mock_block.type = "text"
    mock_block.text = "Text with web citation"
    mock_block.citations = [mock_citation]

    result = client._parse_citations_from_anthropic(mock_block)

    assert result is not None
    assert len(result) > 0


def test_parse_citations_search_result_location(
    mock_anthropic_client: MagicMock,
) -> None:
    """Test parsing citations with search_result_location."""
    client = create_test_anthropic_client(mock_anthropic_client)

    # Create mock citation with search result location
    mock_citation = MagicMock()
    mock_citation.type = "search_result_location"
    mock_citation.title = "Search Result"
    mock_citation.cited_text = "Cited text"
    mock_citation.source = "https://source.com"
    mock_citation.start_block_index = 0
    mock_citation.end_block_index = 1
    mock_citation.file_id = None

    mock_block = MagicMock()
    mock_block.type = "text"
    mock_block.text = "Text with search citation"
    mock_block.citations = [mock_citation]

    result = client._parse_citations_from_anthropic(mock_block)

    assert result is not None
    assert len(result) > 0


def test_parse_citations_char_location_uses_document_title(mock_anthropic_client: MagicMock) -> None:
    """A real char_location citation exposes ``document_title``; parsing must not read a missing ``title``."""
    client = create_test_anthropic_client(mock_anthropic_client)
    citation = BetaCitationCharLocation(
        type="char_location",
        cited_text="The sky is blue.",
        document_index=0,
        document_title="Facts",
        start_char_index=0,
        end_char_index=16,
        file_id=None,
    )
    block = BetaTextBlock(type="text", text="The sky is blue.", citations=[citation])

    result = client._parse_citations_from_anthropic(block)

    assert result is not None
    assert len(result) == 1
    assert result[0]["title"] == "Facts"
    assert result[0]["snippet"] == "The sky is blue."
    assert result[0]["annotated_regions"] == [{"type": "text_span", "start_index": 0, "end_index": 16}]


async def test_streaming_citations_delta_surfaces_annotations(mock_anthropic_client: MagicMock) -> None:
    """Citations streamed as citations_delta events end up as annotations on the text, like non-streaming."""
    char_citation = BetaCitationCharLocation(
        type="char_location",
        cited_text="Paris is sunny today.",
        document_index=0,
        document_title="Weather report",
        start_char_index=0,
        end_char_index=21,
        file_id=None,
    )
    web_citation = BetaCitationsWebSearchResultLocation(
        type="web_search_result_location",
        url="https://example.com/paris",
        title="Paris weather",
        cited_text="Paris is sunny today.",
        encrypted_index="enc-1",
    )

    async def events() -> Any:
        yield _message_start_event("msg_cited")
        yield BetaRawContentBlockStartEvent(
            type="content_block_start", index=0, content_block=BetaTextBlock(type="text", text="", citations=None)
        )
        for citation in (char_citation, web_citation):
            yield BetaRawContentBlockDeltaEvent(
                type="content_block_delta",
                index=0,
                delta=BetaCitationsDelta(type="citations_delta", citation=citation),
            )
        yield BetaRawContentBlockDeltaEvent(
            type="content_block_delta", index=0, delta=BetaTextDelta(type="text_delta", text="It is sunny in Paris.")
        )
        yield _content_block_stop_event()
        yield _message_delta_event("end_turn")
        yield _message_stop_event()

    async def create(**kwargs: Any) -> Any:
        return events()

    client = create_test_anthropic_client(mock_anthropic_client)
    mock_anthropic_client.beta.messages.create.side_effect = create
    stream = client.get_response([Message(role="user", contents=["Weather in Paris?"])], stream=True)
    async for _ in stream:
        pass
    response = await stream.get_final_response()

    assert response.text == "It is sunny in Paris."
    annotations = [
        annotation
        for message in response.messages
        for content in message.contents
        if content.type == "text"
        for annotation in content.annotations or []
    ]
    assert [annotation["title"] for annotation in annotations] == ["Weather report", "Paris weather"]
    assert annotations[1]["url"] == "https://example.com/paris"
    assert all(annotation["snippet"] == "Paris is sunny today." for annotation in annotations)


@pytest.mark.parametrize(
    ("citation_type", "location_fields", "expected_span"),
    [
        ("char_location", {"start_char_index": 2, "end_char_index": 12}, (2, 12)),
        ("page_location", {"start_page_number": 1, "end_page_number": 3}, (1, 3)),
        ("content_block_location", {"start_block_index": 0, "end_block_index": 2}, (0, 2)),
        ("search_result_location", {"start_block_index": 3, "end_block_index": 5}, (3, 5)),
        ("web_search_result_location", {}, None),
    ],
)
def test_parse_citations_marks_source_coordinate_space(
    mock_anthropic_client: MagicMock,
    citation_type: str,
    location_fields: dict[str, int],
    expected_span: tuple[int, int] | None,
) -> None:
    client = create_test_anthropic_client(mock_anthropic_client)
    citation = MagicMock(
        type=citation_type,
        title="Source",
        document_title="Source",
        cited_text="Cited text",
        file_id=None,
        url="https://example.com",
        source="https://example.com",
    )
    citation.configure_mock(**location_fields)
    block = MagicMock(type="text", text="Answer", citations=[citation])

    result = client._parse_citations_from_anthropic(block)

    assert result is not None
    assert len(result) == 1
    annotation = result[0]
    if expected_span is None:
        assert "annotated_regions" not in annotation
        assert "annotated_regions_coordinate_space" not in annotation
    else:
        assert annotation["annotated_regions"] == [
            {"type": "text_span", "start_index": expected_span[0], "end_index": expected_span[1]}
        ]
        assert annotation["annotated_regions_coordinate_space"] == "source"


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_anthropic_integration_tests_disabled
async def test_anthropic_client_integration_tool_rich_content_image() -> None:
    """Integration test: a tool returns an image and the model describes it."""
    image_path = Path(__file__).parent / "assets" / "sample_image.jpg"
    image_bytes = image_path.read_bytes()

    @tool(approval_mode="never_require")
    def get_test_image() -> Content:
        """Return a test image for analysis."""
        return Content.from_data(data=image_bytes, media_type="image/jpeg")

    client = AnthropicClient()
    client.function_invocation_configuration["max_iterations"] = 2

    messages = [Message(role="user", contents=["Call the get_test_image tool and describe what you see."])]

    response = await client.get_response(
        messages=messages,
        options={"tools": [get_test_image], "tool_choice": "auto", "max_tokens": 200},
    )

    assert response is not None
    assert response.text is not None
    assert len(response.text) > 0
    # sample_image.jpg contains a photo of a house; the model should mention it.
    assert "house" in response.text.lower(), f"Model did not describe the house image. Response: {response.text}"


def test_option_translations_single_stop_string_becomes_list() -> None:
    """stop_sequences is an array in the Anthropic API, so a single stop string is wrapped."""
    from agent_framework_anthropic._chat_client import _apply_option_translations

    options: dict[str, Any] = {"stop": "END"}
    _apply_option_translations(options)
    assert options == {"stop_sequences": ["END"]}

    options = {"stop": ["END", "STOP"]}
    _apply_option_translations(options)
    assert options == {"stop_sequences": ["END", "STOP"]}


def test_parse_bash_execution_result_with_files(
    mock_anthropic_client: MagicMock,
) -> None:
    """Bash result files stay nested in the shell tool result outputs (#9342)."""
    client = create_test_anthropic_client(mock_anthropic_client)

    mock_file = MagicMock()
    mock_file.file_id = "file_456"

    mock_content = MagicMock()
    mock_content.stdout = "Output text"
    mock_content.stderr = None
    mock_content.return_code = 0
    mock_content.content = [mock_file]

    mock_block = MagicMock()
    mock_block.type = "bash_code_execution_tool_result"
    mock_block.tool_use_id = "call_bash4"
    mock_block.content = mock_content

    result = client._parse_contents_from_anthropic([mock_block])

    assert len(result) == 1
    assert result[0].type == "shell_tool_result"
    assert result[0].outputs is not None
    hosted_files = [output for output in result[0].outputs if output.type == "hosted_file"]
    assert len(hosted_files) == 1
    assert hosted_files[0].file_id == "file_456"
