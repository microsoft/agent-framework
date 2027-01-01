# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import base64
import datetime
import json
import logging
import os
from typing import Any, NotRequired, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from agent_framework import Agent, Content, FunctionTool, Message, ResponseStream, tool
from agent_framework._settings import SecretString
from agent_framework.exceptions import (
    ChatClientException,
    ChatClientInvalidAuthException,
    ChatClientInvalidRequestException,
    ContentError,
    ResponseInvalidatedException,
)
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel
from typing_extensions import TypedDict

from agent_framework_gemini import (
    GeminiChatClient,
    GeminiChatOptions,
    GeminiEmbeddingClient,
    RawGeminiChatClient,
    ThinkingConfig,
)
from agent_framework_gemini._feature_usage import FeatureIndex


def _has_gemini_integration_credentials() -> bool:
    """Return whether Developer API or Enterprise credentials appear to be configured."""
    if os.getenv("GOOGLE_API_KEY"):
        return True

    enterprise_mode = os.getenv("GOOGLE_GENAI_USE_ENTERPRISE") or os.getenv("GOOGLE_GENAI_USE_VERTEXAI") or ""
    if enterprise_mode.lower() in {"true", "1", "yes", "on"}:
        return bool(
            os.getenv("GOOGLE_CLOUD_PROJECT")
            or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
            or os.getenv("GOOGLE_API_KEY")
        )

    return False


skip_if_no_credentials = pytest.mark.skipif(
    not _has_gemini_integration_credentials(),
    reason="Gemini Developer API or Vertex AI credentials not set; skipping integration tests.",
)

_TEST_MODEL = os.getenv("GOOGLE_MODEL") or "gemini-2.5-flash-lite"


@pytest.fixture(autouse=True)
def clear_enterprise_env(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate unit tests without removing the configured mode from integration tests."""
    if request.node.get_closest_marker("integration") is None:
        monkeypatch.delenv("GOOGLE_GENAI_USE_ENTERPRISE", raising=False)


@pytest.mark.parametrize("mode", ["GOOGLE_GENAI_USE_ENTERPRISE", "GOOGLE_GENAI_USE_VERTEXAI"])
def test_enterprise_integration_gate_accepts_either_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_GENAI_USE_ENTERPRISE", raising=False)
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv(mode, "true")

    assert _has_gemini_integration_credentials()


@pytest.mark.parametrize("client_type", [RawGeminiChatClient, GeminiChatClient])
@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("fail_async_close", [False, True])
async def test_gemini_client_context_ownership(client_type, injected: bool, fail_async_close: bool) -> None:
    sdk_client = MagicMock()
    sdk_client.aio.aclose = AsyncMock(side_effect=RuntimeError("close failed") if fail_async_close else None)
    credential = MagicMock()
    with patch("agent_framework_gemini._sdk_client.genai.Client", return_value=sdk_client):
        client = client_type(
            model="test-model",
            enterprise=True,
            project="test-project",
            location="us-central1",
            credentials=credential,
            client=sdk_client if injected else None,
        )
    if fail_async_close and not injected:
        with pytest.raises(RuntimeError, match="close failed"):
            async with client:
                pass
        sdk_client.aio.aclose.assert_awaited_once()
        sdk_client.close.assert_called_once()
    else:
        async with client as entered:
            assert entered is client
        await client.close()
        assert sdk_client.aio.aclose.await_count == (0 if injected else 1)
        assert sdk_client.close.call_count == (0 if injected else 1)
    credential.close.assert_not_called()


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("GOOGLE_GENAI_USE_ENTERPRISE", "").lower() not in {"true", "1", "yes", "on"},
    reason="Enterprise mode not configured.",
)
def test_integration_fixture_preserves_enterprise_mode() -> None:
    assert os.getenv("GOOGLE_GENAI_USE_ENTERPRISE", "").lower() in {"true", "1", "yes", "on"}


class _ToolListItem(TypedDict):
    title: str
    description: NotRequired[str]


# stub helpers


def _make_part(
    *,
    text: str | None = None,
    thought: bool = False,
    function_call: tuple[str | None, str, dict[str, Any]] | None = None,
    thought_signature: bytes | None = None,
    tool_call: tuple[str | None, types.ToolType, dict[str, Any]] | None = None,
    tool_response: tuple[str | None, types.ToolType, dict[str, Any]] | None = None,
    executable_code: str | None = None,
    code_execution_result: str | None = None,
) -> MagicMock:
    """Build a mock types.Part.

    Args:
        text: Text content of the part.
        thought: Whether this is a thinking/reasoning part.
        function_call: Tuple of (id, name, args) if this is a function call part.
        thought_signature: Opaque Gemini 3 thought signature attached to the part, if any.
        tool_call: Tuple of (id, tool_type, args) if this is a server-side tool call part.
        tool_response: Tuple of (id, tool_type, response) if this is a server-side tool response part.
        executable_code: Source code string for a code execution part.
        code_execution_result: Output string for a code execution result part.
    """
    part = MagicMock()
    part.text = text
    part.thought = thought
    part.thought_signature = thought_signature
    part.function_response = None
    part.tool_call = None
    part.tool_response = None
    part.executable_code = None
    part.code_execution_result = None

    if function_call:
        mock_function_call = MagicMock()
        mock_function_call.id, mock_function_call.name, mock_function_call.args = function_call
        part.function_call = mock_function_call
    else:
        part.function_call = None

    if tool_call:
        mock_tool_call = MagicMock()
        mock_tool_call.id, mock_tool_call.tool_type, mock_tool_call.args = tool_call
        part.tool_call = mock_tool_call

    if tool_response:
        mock_tool_response = MagicMock()
        mock_tool_response.id, mock_tool_response.tool_type, mock_tool_response.response = tool_response
        part.tool_response = mock_tool_response

    if executable_code is not None:
        mock_exec = MagicMock()
        mock_exec.code = executable_code
        part.executable_code = mock_exec

    if code_execution_result is not None:
        mock_result = MagicMock()
        mock_result.output = code_execution_result
        part.code_execution_result = mock_result

    return part


def _make_response(
    parts: list[MagicMock],
    *,
    finish_reason: str | None = "STOP",
    model_version: str = "gemini-2.5-flash-001",
    prompt_tokens: int | None = 10,
    output_tokens: int | None = 5,
    total_tokens: int | None = 15,
    cached_tokens: int | None = None,
    thoughts_tokens: int | None = None,
    tool_use_prompt_tokens: int | None = None,
) -> MagicMock:
    """Build a mock types.GenerateContentResponse."""
    response = MagicMock()
    candidate = MagicMock()
    candidate.content.parts = parts

    if finish_reason:
        candidate.finish_reason.name = finish_reason
    else:
        candidate.finish_reason = None

    response.candidates = [candidate]
    response.finish_reason = finish_reason
    response.model_version = model_version
    response.prompt_feedback = None

    if prompt_tokens is not None or output_tokens is not None:
        usage = MagicMock()
        usage.prompt_token_count = prompt_tokens
        usage.candidates_token_count = output_tokens
        usage.total_token_count = total_tokens
        usage.cached_content_token_count = cached_tokens
        usage.thoughts_token_count = thoughts_tokens
        usage.tool_use_prompt_token_count = tool_use_prompt_tokens
        response.usage_metadata = usage
    else:
        response.usage_metadata = None

    return response


async def _async_iter(items: list[Any]):
    """Async generator used to simulate generate_content_stream results."""
    for item in items:
        yield item


def _make_gemini_client(
    model: str | None = "gemini-2.5-flash",
    mock_client: MagicMock | None = None,
    **kwargs: Any,
) -> tuple[GeminiChatClient, MagicMock]:
    """Return a (GeminiChatClient, mock_genai_client) pair."""
    mock = mock_client or MagicMock()
    mock._api_client.vertexai = False
    mock._api_client._http_options.base_url = "https://generativelanguage.googleapis.com/"
    client = GeminiChatClient(client=mock, model=model, **kwargs)
    return client, mock


def test_agent_accepts_gemini_chat_clients() -> None:
    mock = MagicMock()
    mock._api_client.vertexai = False
    mock._api_client._http_options.base_url = "https://generativelanguage.googleapis.com/"

    raw_client = RawGeminiChatClient(client=mock, model="gemini-2.5-flash")
    raw_agent = Agent(client=raw_client, instructions="test agent")
    assert raw_agent.client is raw_client

    client, _ = _make_gemini_client(model="gemini-2.5-flash")
    agent = Agent(client=client, instructions="test agent")
    assert agent.client is client


def _parts(content: types.Content) -> list[types.Part]:
    assert content.parts is not None
    return content.parts


def _function_calling_config(config: types.GenerateContentConfig) -> types.FunctionCallingConfig:
    assert config.tool_config is not None
    function_calling_config = config.tool_config.function_calling_config
    assert function_calling_config is not None
    return function_calling_config


def _first_function_declaration(config: types.GenerateContentConfig) -> types.FunctionDeclaration:
    assert config.tools is not None
    tool = cast(types.Tool, config.tools[0])
    assert tool.function_declarations is not None
    return tool.function_declarations[0]


# settings & initialisation


def test_model_stored_on_instance() -> None:
    """Stores the model identifier on the instance so it can be read back."""
    client, _ = _make_gemini_client(model="gemini-2.5-pro")
    assert client.model == "gemini-2.5-pro"


def test_client_created_from_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Initialises successfully when the API key is supplied via environment variable."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-123")
    client = GeminiChatClient(model="gemini-2.5-flash")
    assert client.model == "gemini-2.5-flash"


@pytest.mark.parametrize("api_key", [None, "explicit-key", SecretString("explicit-key")], ids=["env", "str", "secret"])
def test_client_created_from_google_api_key_env(
    monkeypatch: pytest.MonkeyPatch, api_key: str | SecretString | None
) -> None:
    """Initialises successfully when the SDK-standard Google API key environment variable is set."""
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-123")
    monkeypatch.setenv("GOOGLE_MODEL", "gemini-2.5-flash-lite")

    mock_client = MagicMock()
    mock_client._api_client.vertexai = False
    mock_client._api_client._http_options.base_url = "https://generativelanguage.googleapis.com/"

    with patch("agent_framework_gemini._chat_client.genai.Client") as client_factory:
        client_factory.return_value = mock_client
        client = GeminiChatClient(api_key=api_key)

    assert type(client_factory.call_args.kwargs["api_key"]) is str
    assert client_factory.call_args.kwargs["api_key"] == ("test-key-123" if api_key is None else "explicit-key")
    assert "vertexai" not in client_factory.call_args.kwargs
    assert client.model == "gemini-2.5-flash-lite"
    assert client.service_url() == "https://generativelanguage.googleapis.com"


def test_client_created_from_vertex_ai_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Initialises a Vertex AI client when the SDK-standard Vertex AI environment variables are set."""
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")

    mock_client = MagicMock()
    mock_client._api_client.vertexai = True
    mock_client._api_client._http_options.base_url = "https://aiplatform.googleapis.com/"

    with patch("agent_framework_gemini._chat_client.genai.Client", return_value=mock_client) as client_factory:
        client = GeminiChatClient()

    assert client_factory.call_args.kwargs["vertexai"] is True
    assert client_factory.call_args.kwargs["project"] == "test-project"
    assert client_factory.call_args.kwargs["location"] == "global"
    assert "api_key" not in client_factory.call_args.kwargs
    assert client.service_url() == "https://aiplatform.googleapis.com"


def test_chat_clients_created_from_enterprise_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both chat layers share the current Enterprise settings with the embedding client."""
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.setenv("GOOGLE_GENAI_USE_ENTERPRISE", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")

    mock_client = MagicMock()
    mock_client._api_client.vertexai = True
    mock_client._api_client._http_options.base_url = "https://aiplatform.googleapis.com/"
    with patch("agent_framework_gemini._sdk_client.genai.Client", return_value=mock_client) as factory:
        raw = RawGeminiChatClient()
        full = GeminiChatClient()

    assert factory.call_count == 2
    for call in factory.call_args_list:
        assert call.kwargs["enterprise"] is True
        assert "vertexai" not in call.kwargs
        assert call.kwargs["project"] == "project"
        assert call.kwargs["location"] == "global"
        assert "api_key" not in call.kwargs
    assert raw.service_url() == full.service_url() == "https://aiplatform.googleapis.com"


def test_chat_rejects_conflicting_enterprise_and_vertex_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_GENAI_USE_ENTERPRISE", "true")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "false")
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    with pytest.raises(ValueError, match="cannot disagree"):
        GeminiChatClient(model="gemini-2.5-flash")


def test_google_settings_are_used_when_gemini_aliases_are_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only ``GOOGLE_*`` settings configure the connector."""
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-model")
    monkeypatch.setenv("GOOGLE_API_KEY", "google-key")
    monkeypatch.setenv("GOOGLE_MODEL", "google-model")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "google-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")

    mock_client = MagicMock()
    mock_client._api_client.vertexai = True
    mock_client._api_client._http_options.base_url = "https://aiplatform.googleapis.com/"

    with patch("agent_framework_gemini._chat_client.genai.Client", return_value=mock_client) as client_factory:
        client = GeminiChatClient()

    assert client_factory.call_args.kwargs["vertexai"] is True
    assert client_factory.call_args.kwargs["project"] == "google-project"
    assert client_factory.call_args.kwargs["location"] == "global"
    assert "api_key" not in client_factory.call_args.kwargs
    assert client.model == "google-model"
    assert client.service_url() == "https://aiplatform.googleapis.com"


def test_gemini_only_environment_is_not_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_MODEL", raising=False)
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "legacy-key")
    monkeypatch.setenv("GEMINI_MODEL", "legacy-model")

    with pytest.raises(ValueError, match="GOOGLE_API_KEY"):
        GeminiChatClient()

    injected, _ = _make_gemini_client(model=None)
    assert injected.model is None


@pytest.mark.parametrize("google_key", ["", " "])
def test_blank_google_key_does_not_fall_back_to_gemini_key(monkeypatch: pytest.MonkeyPatch, google_key: str) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", google_key)
    monkeypatch.setenv("GEMINI_API_KEY", "legacy-key")
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)

    with (
        patch("agent_framework_gemini._sdk_client.genai.Client") as factory,
        pytest.raises(ValueError, match="GOOGLE_API_KEY"),
    ):
        GeminiChatClient(model="gemini-2.5-flash")
    factory.assert_not_called()


def test_missing_api_key_raises_when_no_client_injected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Raises ValueError when the configured Google credentials are missing."""
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)

    with pytest.raises(ValueError, match="requires an API key when Vertex AI is not enabled"):
        GeminiChatClient(model="gemini-2.5-flash")


@pytest.mark.parametrize("api_key", [None, "explicit-key", SecretString("explicit-key")], ids=["env", "str", "secret"])
def test_vertex_ai_express_mode_uses_api_key(
    monkeypatch: pytest.MonkeyPatch, api_key: str | SecretString | None
) -> None:
    """Passes the API key in Vertex AI express mode when no project/location pair is configured."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-123")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)

    mock_client = MagicMock()
    mock_client._api_client.vertexai = True
    mock_client._api_client._http_options.base_url = "https://aiplatform.googleapis.com/"

    with patch("agent_framework_gemini._chat_client.genai.Client", return_value=mock_client) as client_factory:
        client = GeminiChatClient(model="gemini-2.5-flash-lite", api_key=api_key)

    assert client_factory.call_args.kwargs["vertexai"] is True
    assert type(client_factory.call_args.kwargs["api_key"]) is str
    assert client_factory.call_args.kwargs["api_key"] == ("test-key-123" if api_key is None else "explicit-key")
    assert "project" not in client_factory.call_args.kwargs
    assert "location" not in client_factory.call_args.kwargs
    assert client.service_url() == "https://aiplatform.googleapis.com"


def test_vertex_ai_requires_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Raises a deterministic error when Vertex AI is enabled without any auth configuration."""
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)

    with pytest.raises(ValueError, match="requires Vertex AI credentials or configuration"):
        GeminiChatClient(model="gemini-2.5-flash")


def test_vertex_ai_requires_project_and_location_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """Raises a deterministic error when only one Vertex AI location setting is present."""
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)

    with pytest.raises(ValueError, match="requires both GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_LOCATION"):
        GeminiChatClient(model="gemini-2.5-flash")


async def test_missing_model_raises_on_get_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """Raises ValueError at call time when no model is set on the client or in options."""
    monkeypatch.delenv("GOOGLE_MODEL", raising=False)
    client, mock = _make_gemini_client(model=None)  # type: ignore[arg-type]
    mock.aio.models.generate_content = AsyncMock()

    with pytest.raises(ValueError, match="model"):
        await client.get_response(messages=[Message(role="user", contents=[Content.from_text("hi")])])


# text response


async def test_get_response_returns_text() -> None:
    """Returns the model's text reply in the first message of the response."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hello!")]))

    with patch("agent_framework_gemini._chat_client.mark_feature_used") as mark_feature_used:
        response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    mark_feature_used.assert_called_once_with(FeatureIndex.GEMINI)
    assert response.messages[0].text == "Hello!"


@pytest.mark.parametrize(
    ("sdk_exception", "expected_exception"),
    [
        (genai_errors.ClientError(401, {"error": {"message": "invalid api key"}}), ChatClientInvalidAuthException),
        (genai_errors.ClientError(403, {"error": {"message": "permission denied"}}), ChatClientInvalidAuthException),
        (genai_errors.ClientError(400, {"error": {"message": "bad request"}}), ChatClientInvalidRequestException),
        (genai_errors.ServerError(500, {"error": {"message": "server error"}}), ChatClientException),
        # Not a google-genai APIError at all (transport failure, credential refresh, ...):
        # must still be wrapped so ``except ChatClientException`` callers never see it raw.
        (RuntimeError("connection reset"), ChatClientException),
    ],
)
async def test_get_response_wraps_sdk_errors(sdk_exception: Exception, expected_exception: type[Exception]) -> None:
    """Non-streaming get_response must translate raw google-genai SDK errors into the
    framework's ChatClientException hierarchy, matching every other provider
    (OpenAI, Anthropic, Mistral, Ollama, Bedrock)."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(side_effect=sdk_exception)

    with pytest.raises(expected_exception, match="Gemini"):
        await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])


async def test_get_response_streaming_wraps_sdk_errors() -> None:
    """Streaming get_response must translate raw google-genai SDK errors into the
    framework's ChatClientException hierarchy too, both when the call itself fails
    and when the failure happens partway through iterating the stream."""
    # 1. Failure raised by the generate_content_stream call itself.
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content_stream = AsyncMock(
        side_effect=genai_errors.ClientError(401, {"error": {"message": "invalid api key"}})
    )
    with pytest.raises(ChatClientInvalidAuthException, match="Gemini"):
        async for _ in client.get_response(
            messages=[Message(role="user", contents=[Content.from_text("Hi")])], stream=True
        ):
            pass

    # 2. Failure raised mid-stream, after at least one chunk has been yielded.
    async def _raise_after_first_chunk(**_: Any):
        yield _make_response([_make_part(text="partial")])
        raise genai_errors.ClientError(403, {"error": {"message": "permission denied"}})

    client, mock = _make_gemini_client()
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_raise_after_first_chunk())
    with pytest.raises(ChatClientInvalidAuthException, match="Gemini"):
        async for _ in client.get_response(
            messages=[Message(role="user", contents=[Content.from_text("Hi")])], stream=True
        ):
            pass


async def test_get_response_model_from_response() -> None:
    """Populates ChatResponse.model from the model_version field in the API response."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response([_make_part(text="Hi")], model_version="gemini-2.5-pro-002")
    )

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    assert response.model == "gemini-2.5-pro-002"


async def test_get_response_model_falls_back_to_configured_model() -> None:
    """Falls back to the configured model when the response carries no model_version."""
    client, mock = _make_gemini_client()
    raw = _make_response([_make_part(text="Hi")])
    raw.model_version = None
    mock.aio.models.generate_content = AsyncMock(return_value=raw)

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    assert response.model == "gemini-2.5-flash"


@pytest.mark.parametrize("stream", [False, True])
async def test_get_response_reports_requested_model_on_both_paths(stream: bool) -> None:
    """Without a model_version, both paths report the model requested in options, not the client default."""
    client, mock = _make_gemini_client(model="gemini-2.5-flash")
    raw = _make_response([_make_part(text="Hi")])
    raw.model_version = None
    mock.aio.models.generate_content = AsyncMock(return_value=raw)
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter([raw]))
    messages = [Message(role="user", contents=[Content.from_text("Hi")])]

    if stream:
        response = await client.get_response(
            messages=messages, options={"model": "gemini-2.5-pro"}, stream=True
        ).get_final_response()
    else:
        response = await client.get_response(messages=messages, options={"model": "gemini-2.5-pro"})

    assert response.model == "gemini-2.5-pro"


async def test_get_response_streaming_model_from_chunk() -> None:
    """Populates the update model from the model_version field on each chunk."""
    client, mock = _make_gemini_client()
    chunks = [_make_response([_make_part(text="Hi")], model_version="gemini-2.5-pro-002")]
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter(chunks))

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        stream=True,
    )
    updates = [update async for update in stream]

    assert updates[0].model == "gemini-2.5-pro-002"


async def test_get_response_streaming_model_falls_back_to_configured_model() -> None:
    """Falls back to the configured model when a chunk carries no model_version."""
    client, mock = _make_gemini_client()
    chunk = _make_response([_make_part(text="Hi")])
    chunk.model_version = None
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter([chunk]))

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        stream=True,
    )
    updates = [update async for update in stream]

    assert updates[0].model == "gemini-2.5-flash"


async def test_get_response_streaming_model_falls_back_to_requested_model() -> None:
    """Falls back to the model requested in options, not the client default."""
    client, mock = _make_gemini_client(model="gemini-2.5-flash")
    chunk = _make_response([_make_part(text="Hi")])
    chunk.model_version = None
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter([chunk]))

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"model": "gemini-2.5-pro"},
        stream=True,
    )
    updates = [update async for update in stream]

    assert updates[0].model == "gemini-2.5-pro"


async def test_get_response_streaming_keeps_model_version_seen_earlier() -> None:
    """A later chunk without model_version must not replace a version already seen in the stream."""
    client, mock = _make_gemini_client(model="gemini-2.5-flash")
    first = _make_response([_make_part(text="Hi")], finish_reason=None, model_version="gemini-2.5-pro-002")
    last = _make_response([_make_part(text="!")], finish_reason="STOP")
    last.model_version = None
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter([first, last]))

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"model": "gemini-2.5-pro"},
        stream=True,
    )
    updates = [update async for update in stream]
    final = await stream.get_final_response()

    assert [update.model for update in updates] == ["gemini-2.5-pro-002", "gemini-2.5-pro-002"]
    assert final.model == "gemini-2.5-pro-002"


async def test_get_response_uses_model_from_options() -> None:
    """Uses the model specified in options, overriding the client's default."""
    client, mock = _make_gemini_client(model="gemini-2.5-flash")
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"model": "gemini-2.5-pro"},
    )

    call_kwargs = mock.aio.models.generate_content.call_args.kwargs
    assert call_kwargs["model"] == "gemini-2.5-pro"


async def test_get_response_usage_details() -> None:
    """Surfaces input, output, and total token counts from the API usage metadata."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response(
            [_make_part(text="Hi")],
            prompt_tokens=20,
            output_tokens=8,
            total_tokens=28,
        )
    )

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    assert response.usage_details is not None
    assert response.usage_details["input_token_count"] == 20
    assert response.usage_details["output_token_count"] == 8
    assert response.usage_details["total_token_count"] == 28


async def test_get_response_usage_details_includes_cached_and_reasoning_tokens() -> None:
    """Surfaces Gemini cached-content and thinking token counts into the canonical usage fields."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response(
            [_make_part(text="Hi")],
            prompt_tokens=20,
            output_tokens=8,
            total_tokens=34,
            cached_tokens=12,
            thoughts_tokens=6,
        )
    )

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    assert response.usage_details is not None
    assert response.usage_details["cache_read_input_token_count"] == 12
    assert response.usage_details["reasoning_output_token_count"] == 6


async def test_get_response_output_token_count_includes_thinking_tokens() -> None:
    """Gemini reports thinking tokens outside candidates_token_count; output_token_count must include them."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response(
            [_make_part(text="Hi")],
            prompt_tokens=1200,
            output_tokens=80,
            total_tokens=2180,
            thoughts_tokens=900,
        )
    )

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    usage = response.usage_details
    assert usage is not None
    assert usage["output_token_count"] == 980
    assert usage["reasoning_output_token_count"] == 900
    input_tokens = usage["input_token_count"]
    output_tokens = usage["output_token_count"]
    assert input_tokens is not None and output_tokens is not None
    assert input_tokens + output_tokens == usage["total_token_count"]


async def test_get_response_input_token_count_set_when_only_tool_use_prompt_tokens_reported() -> None:
    """If prompt_token_count is missing but tool-use prompt tokens are present, input still counts them."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response(
            [_make_part(text="Hi")],
            prompt_tokens=None,
            output_tokens=80,
            total_tokens=430,
            tool_use_prompt_tokens=350,
        )
    )

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    usage = response.usage_details
    assert usage is not None
    assert usage["input_token_count"] == 350
    assert usage["output_token_count"] == 80


async def test_get_response_input_token_count_includes_tool_use_prompt_tokens() -> None:
    """Tool-use prompt tokens (e.g. Google Search results fed back to the model) count as input."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response(
            [_make_part(text="Hi")],
            prompt_tokens=1200,
            output_tokens=80,
            total_tokens=2530,
            cached_tokens=1024,
            thoughts_tokens=900,
            tool_use_prompt_tokens=350,
        )
    )

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    usage = response.usage_details
    assert usage is not None
    assert usage["input_token_count"] == 1550
    assert usage["output_token_count"] == 980
    assert usage["total_token_count"] == 2530
    assert usage["cache_read_input_token_count"] == 1024


async def test_get_response_output_token_count_with_only_thinking_tokens() -> None:
    """A response cut off while thinking has no candidates_token_count but still produced output tokens."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response(
            [_make_part(text="")],
            finish_reason="MAX_TOKENS",
            prompt_tokens=10,
            output_tokens=None,
            total_tokens=110,
            thoughts_tokens=100,
        )
    )

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    assert response.usage_details is not None
    assert response.usage_details["output_token_count"] == 100
    assert response.usage_details["reasoning_output_token_count"] == 100


async def test_get_response_no_usage_when_metadata_absent() -> None:
    """Returns None for usage_details when the API response includes no usage metadata."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response([_make_part(text="Hi")], prompt_tokens=None, output_tokens=None)
    )

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    assert not response.usage_details


# finish reasons


@pytest.mark.parametrize(
    ("gemini_reason", "expected"),
    [
        # Currently-mapped values: must keep mapping to exactly what they map to today.
        ("STOP", "stop"),
        ("MAX_TOKENS", "length"),
        ("SAFETY", "content_filter"),
        ("RECITATION", "content_filter"),
        ("LANGUAGE", "content_filter"),
        ("BLOCKLIST", "content_filter"),
        ("PROHIBITED_CONTENT", "content_filter"),
        ("SPII", "content_filter"),
        ("IMAGE_SAFETY", "content_filter"),
        ("IMAGE_PROHIBITED_CONTENT", "content_filter"),
        ("IMAGE_RECITATION", "content_filter"),
        ("MALFORMED_FUNCTION_CALL", "tool_calls"),
        ("UNEXPECTED_TOOL_CALL", "tool_calls"),
        # Real google-genai FinishReason values with no entry in _FINISH_REASON_MAP: must now
        # pass through as the raw string instead of being silently dropped to None.
        ("OTHER", "OTHER"),
        ("TOO_MANY_TOOL_CALLS", "TOO_MANY_TOOL_CALLS"),
        ("NO_IMAGE", "NO_IMAGE"),
        ("IMAGE_OTHER", "IMAGE_OTHER"),
        # Absent / unspecified: must still yield None.
        (None, None),
        ("FINISH_REASON_UNSPECIFIED", None),
    ],
)
async def test_finish_reason_mapping(gemini_reason: str | None, expected: str | None) -> None:
    """Maps Gemini finish reason strings to the correct FinishReasonLiteral values.

    Unmapped-but-real provider values (e.g. TOO_MANY_TOOL_CALLS) must pass through as the raw
    string rather than vanishing to None, mirroring the fallback PR #7105 added for the other
    chat clients (bedrock, claude, core, github_copilot, ollama, openai) but not gemini.
    FINISH_REASON_UNSPECIFIED and an absent reason remain the legitimate None cases.
    """
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response([_make_part(text="Hi")], finish_reason=gemini_reason)
    )

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    assert response.finish_reason == expected


async def test_unmapped_finish_reason_still_attaches_usage_on_streamed_final_chunk() -> None:
    """An unmapped provider finish reason must not suppress the final chunk's usage/token accounting.

    Before this fix, `_process_chunk` attached usage only when `_map_finish_reason` returned a
    non-None value. Since TOO_MANY_TOOL_CALLS is a real google-genai FinishReason absent from
    `_FINISH_REASON_MAP`, it mapped to None, which silently dropped both the finish reason and
    the whole turn's usage/token accounting for the final streamed chunk.
    """
    client, mock = _make_gemini_client()
    chunks = [
        _make_response([_make_part(text="Hello ")], finish_reason=None, prompt_tokens=None, output_tokens=None),
        _make_response(
            [_make_part(text="world!")],
            finish_reason="TOO_MANY_TOOL_CALLS",
            prompt_tokens=10,
            output_tokens=5,
        ),
    ]
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter(chunks))

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        stream=True,
    )

    updates = [update async for update in stream]

    assert updates[-1].finish_reason == "TOO_MANY_TOOL_CALLS"
    assert all(
        content.merge_mode == "append" for update in updates for content in update.contents if content.type == "text"
    )
    assert all(
        content.merge_mode == "replace" for update in updates for content in update.contents if content.type == "usage"
    )
    assert any(c.type == "usage" for c in updates[-1].contents)


# message conversion


async def test_system_message_extracted_to_system_instruction() -> None:
    """Extracts a system role message from the conversation and sends it as the system instruction."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[
            Message(role="system", contents=[Content.from_text("You are concise.")]),
            Message(role="user", contents=[Content.from_text("Hi")]),
        ]
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.system_instruction == "You are concise."


async def test_multiple_system_messages_concatenated() -> None:
    """Joins multiple system messages into a single system instruction string."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[
            Message(role="system", contents=[Content.from_text("Be concise.")]),
            Message(role="system", contents=[Content.from_text("Use bullet points.")]),
            Message(role="user", contents=[Content.from_text("Hi")]),
        ]
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert isinstance(config.system_instruction, str)
    assert "Be concise." in config.system_instruction
    assert "Use bullet points." in config.system_instruction


async def test_instructions_option_merged_with_system_instruction() -> None:
    """Prepends the instructions option to the system message when both are present."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[
            Message(role="system", contents=[Content.from_text("Be concise.")]),
            Message(role="user", contents=[Content.from_text("Hi")]),
        ],
        options={"instructions": "Always respond in French."},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert isinstance(config.system_instruction, str)
    assert "Always respond in French." in config.system_instruction
    assert "Be concise." in config.system_instruction


async def test_instructions_option_without_system_message() -> None:
    """Uses the instructions option as the sole system instruction when no system message is present."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"instructions": "Be helpful."},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.system_instruction == "Be helpful."


async def test_assistant_role_mapped_to_model() -> None:
    """Maps the framework 'assistant' role to the 'model' role expected by the Gemini API."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Sure")]))

    await client.get_response(
        messages=[
            Message(role="user", contents=[Content.from_text("Hello")]),
            Message(role="assistant", contents=[Content.from_text("Hi there")]),
            Message(role="user", contents=[Content.from_text("Follow up")]),
        ]
    )

    contents: list[types.Content] = mock.aio.models.generate_content.call_args.kwargs["contents"]
    roles = [c.role for c in contents]
    assert roles == ["user", "model", "user"]


async def test_tool_messages_collapsed_into_single_user_message() -> None:
    """Consecutive tool messages must be collapsed into one role='user' message
    with multiple functionResponse parts (parallel tool call pattern).
    """
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Done")]))

    await client.get_response(
        messages=[
            Message(role="user", contents=[Content.from_text("Run both")]),
            Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id="c1", name="tool_a", arguments={}),
                    Content.from_function_call(call_id="c2", name="tool_b", arguments={}),
                ],
            ),
            Message(role="tool", contents=[Content.from_function_result(call_id="c1", result="res_a")]),
            Message(role="tool", contents=[Content.from_function_result(call_id="c2", result="res_b")]),
        ]
    )

    contents: list[types.Content] = mock.aio.models.generate_content.call_args.kwargs["contents"]
    # user, model (with 2 function calls), user (with 2 function responses)
    assert contents[-1].role == "user"
    assert len(_parts(contents[-1])) == 2


async def test_function_result_name_resolved_from_call_history() -> None:
    """function_result name must come from the matching function_call in history."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Done")]))

    await client.get_response(
        messages=[
            Message(role="user", contents=[Content.from_text("Go")]),
            Message(
                role="assistant",
                contents=[Content.from_function_call(call_id="call-42", name="get_weather", arguments={})],
            ),
            Message(role="tool", contents=[Content.from_function_result(call_id="call-42", result="sunny")]),
        ]
    )

    contents: list[types.Content] = mock.aio.models.generate_content.call_args.kwargs["contents"]
    tool_user_msg = contents[-1]
    assert tool_user_msg.role == "user"
    function_response = _parts(tool_user_msg)[0].function_response
    assert function_response is not None
    assert function_response.name == "get_weather"
    assert function_response.id == "call-42"
    assert function_response.parts is None


@pytest.mark.parametrize("model", ["gemini-3-flash-preview", "gemini-4-carbon"])
def test_supported_gemini_function_results_keep_json_and_attach_inline_media_to_the_matching_call(model: str) -> None:
    """Keeps each JSON result and associates its image or PDF with the matching call ID."""
    client, _ = _make_gemini_client(model="gemini-2.5-flash")
    image = b"\x89PNG\r\n\x1a\nimage"
    pdf = b"%PDF-1.7\nsynthetic document"
    messages = [
        Message(role="user", contents=[Content.from_text("Read the report and inspect the image.")]),
        Message(
            role="assistant",
            contents=[
                Content.from_function_call(call_id="image-call", name="get_file", arguments={}),
                Content.from_function_call(call_id="pdf-call", name="get_file", arguments={}),
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_function_result(
                    call_id="pdf-call",
                    result=[
                        Content.from_text('{"file": "report.pdf"}'),
                        Content.from_data(data=pdf, media_type="application/pdf"),
                    ],
                )
            ],
        ),
        Message(
            role="tool",
            contents=[
                Content.from_function_result(
                    call_id="image-call",
                    result=[
                        Content.from_text('{"file": "image.png"}'),
                        Content.from_data(data=image, media_type="image/png"),
                    ],
                )
            ],
        ),
    ]

    resolved_model, contents, _ = client._prepare_request(messages, {"model": model})

    assert resolved_model == model
    function_responses = {
        part.function_response.id: part.function_response
        for part in _parts(contents[-1])
        if part.function_response is not None
    }
    assert function_responses["pdf-call"].response == {"file": "report.pdf"}
    assert function_responses["image-call"].response == {"file": "image.png"}
    pdf_parts = function_responses["pdf-call"].parts
    assert pdf_parts is not None
    assert len(pdf_parts) == 1
    pdf_data = pdf_parts[0].inline_data
    assert pdf_data is not None
    assert pdf_data.mime_type == "application/pdf"
    assert pdf_data.data == pdf
    image_parts = function_responses["image-call"].parts
    assert image_parts is not None
    assert len(image_parts) == 1
    image_data = image_parts[0].inline_data
    assert image_data is not None
    assert image_data.mime_type == "image/png"
    assert image_data.data == image


def test_gemini_function_result_skips_malformed_base64_and_preserves_valid_sibling(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _ = _make_gemini_client(model="gemini-3-flash-preview")
    malformed_payload = "JVBERi0xLjcK----"
    pdf = b"%PDF-1.7\nvalid sibling"
    messages = [
        Message(role="assistant", contents=[Content.from_function_call(call_id="file-call", name="get_file")]),
        Message(
            role="tool",
            contents=[
                Content.from_function_result(
                    call_id="file-call",
                    result=[
                        Content.from_text('{"file": "report.pdf"}'),
                        Content.from_uri(uri=f"data:application/pdf;base64,{malformed_payload}"),
                        Content.from_data(data=pdf, media_type="application/pdf"),
                    ],
                )
            ],
        ),
    ]

    with caplog.at_level(logging.WARNING, logger="agent_framework.gemini"):
        _, contents = client._prepare_gemini_messages(messages)

    function_response = _parts(contents[-1])[0].function_response
    assert function_response is not None
    assert function_response.response == {"file": "report.pdf"}
    assert function_response.parts is not None
    assert len(function_response.parts) == 1
    inline_data = function_response.parts[0].inline_data
    assert inline_data is not None
    assert inline_data.data == pdf
    assert inline_data.mime_type == "application/pdf"
    assert any("inline data is not valid base64" in record.message for record in caplog.records)
    assert malformed_payload not in caplog.text


def test_older_gemini_model_warns_and_preserves_json_when_result_has_inline_media(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Does not attach tool-result media to models without documented native support."""
    client, _ = _make_gemini_client(model="gemini-3-flash-preview")
    image = b"private-image-payload"
    messages = [
        Message(role="assistant", contents=[Content.from_function_call(call_id="image-call", name="get_file")]),
        Message(
            role="tool",
            contents=[
                Content.from_function_result(
                    call_id="image-call",
                    result=[
                        Content.from_text('{"file": "image.png"}'),
                        Content.from_data(data=image, media_type="image/png"),
                    ],
                )
            ],
        ),
    ]

    with caplog.at_level(logging.WARNING, logger="agent_framework.gemini"):
        model, contents, _ = client._prepare_request(messages, {"model": "gemini-2.5-flash"})

    assert model == "gemini-2.5-flash"
    function_response = _parts(contents[-1])[0].function_response
    assert function_response is not None
    assert function_response.response == {"file": "image.png"}
    assert function_response.parts is None
    assert any("function-result media" in record.message for record in caplog.records)
    assert "private-image-payload" not in caplog.text


@pytest.mark.parametrize("media_type", ["image/gif", "application/octet-stream"])
def test_gemini_3_function_result_warns_for_unsupported_media_without_logging_contents(
    caplog: pytest.LogCaptureFixture, media_type: str
) -> None:
    """Warns when result media cannot be attached without exposing its contents."""
    client, _ = _make_gemini_client(model="gemini-3-flash-preview")
    unsupported_payload = b"private-unsupported-payload"
    messages = [
        Message(role="assistant", contents=[Content.from_function_call(call_id="file-call", name="get_file")]),
        Message(
            role="tool",
            contents=[
                Content.from_function_result(
                    call_id="file-call",
                    result=[
                        Content.from_text('{"file": "archive.bin"}'),
                        Content.from_data(data=unsupported_payload, media_type=media_type),
                    ],
                )
            ],
        ),
    ]

    with caplog.at_level(logging.WARNING, logger="agent_framework.gemini"):
        _, contents = client._prepare_gemini_messages(messages)

    function_response = _parts(contents[-1])[0].function_response
    assert function_response is not None
    assert function_response.response == {"file": "archive.bin"}
    assert function_response.parts is None
    assert any("only supported inline images and PDFs" in record.message for record in caplog.records)
    assert "private-unsupported-payload" not in caplog.text


async def test_function_result_resolved_when_call_id_was_generated() -> None:
    """When a function_call has no call_id and a fallback is generated, the subsequent
    function_result referencing that generated ID must still resolve the function name.
    """
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Done")]))

    generated_id = "tool-call-generated-123"
    with patch.object(client, "_generate_tool_call_id", return_value=generated_id):
        await client.get_response(
            messages=[
                Message(role="user", contents=[Content.from_text("Go")]),
                Message(
                    role="assistant",
                    contents=[Content.from_function_call(call_id=cast(str, None), name="get_weather", arguments={})],
                ),
                Message(
                    role="tool",
                    contents=[Content.from_function_result(call_id=generated_id, result="sunny")],
                ),
            ]
        )

    contents: list[types.Content] = mock.aio.models.generate_content.call_args.kwargs["contents"]
    tool_turn = next(c for c in contents if c.role == "user" and any(p.function_response for p in _parts(c)))
    function_response = _parts(tool_turn)[0].function_response
    assert function_response is not None
    assert function_response.name == "get_weather"
    assert function_response.id == generated_id


async def test_function_result_without_matching_call_is_skipped(caplog: pytest.LogCaptureFixture) -> None:
    """A function_result with no prior function_call in history should be skipped with a warning."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Done")]))

    with caplog.at_level(logging.WARNING, logger="agent_framework.gemini"):
        await client.get_response(
            messages=[
                Message(role="user", contents=[Content.from_text("Go")]),
                Message(
                    role="tool",
                    contents=[Content.from_function_result(call_id="unknown-id", result="oops")],
                ),
                Message(role="user", contents=[Content.from_text("What happened?")]),
            ]
        )

    assert any("unknown-id" in r.message or "function_result" in r.message.lower() for r in caplog.records)


async def test_message_with_only_unsupported_content_type_is_skipped() -> None:
    """A user message whose contents produce no convertible parts is dropped from the request."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Done")]))

    await client.get_response(
        messages=[
            Message(role="user", contents=[Content.from_function_result(call_id="x", result="y")]),
            Message(role="user", contents=[Content.from_text("Follow up")]),
        ]
    )

    contents: list[types.Content] = mock.aio.models.generate_content.call_args.kwargs["contents"]
    assert len(contents) == 1
    assert _parts(contents[0])[0].text == "Follow up"


async def test_non_function_result_content_in_tool_message_is_skipped() -> None:
    """Unexpected content types inside a tool message are silently ignored."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Done")]))

    await client.get_response(
        messages=[
            Message(role="user", contents=[Content.from_text("Hi")]),
            Message(role="tool", contents=[Content.from_text("unexpected")]),
        ]
    )

    contents: list[types.Content] = mock.aio.models.generate_content.call_args.kwargs["contents"]
    assert len(contents) == 1


# thinking parts


async def test_thinking_parts_are_surfaced_as_reasoning() -> None:
    """Surfaces thought-summary parts as text_reasoning content alongside the final answer."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response([
            _make_part(text="I should think first...", thought=True),
            _make_part(text="The answer is 42."),
        ])
    )

    response = await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("What is the answer?")])]
    )

    contents = response.messages[0].contents
    assert len(contents) == 2
    assert contents[0].type == "text_reasoning"
    assert contents[0].text == "I should think first..."
    assert contents[1].type == "text"
    assert response.messages[0].text == "The answer is 42."


async def test_empty_thinking_part_produces_no_reasoning_content() -> None:
    """A thought part with no text yields no content rather than empty reasoning."""
    client, _ = _make_gemini_client()

    contents = client._parse_parts([
        _make_part(text=None, thought=True),
        _make_part(text="The answer is 42."),
    ])

    assert len(contents) == 1
    assert contents[0].type == "text"
    assert contents[0].text == "The answer is 42."


def test_function_call_part_preserves_thought_signature_from_raw_part() -> None:
    """Reuses the original Gemini Part so tool loops retain thought_signature metadata."""
    client, _ = _make_gemini_client()
    raw_part = types.Part(
        function_call=types.FunctionCall(id="call-1", name="get_weather", args={"location": "Paris"}),
        thought_signature=b"sig-123",
    )
    content = Content.from_function_call(
        call_id="call-1",
        name="get_weather",
        arguments={"location": "Paris"},
        raw_representation=raw_part,
    )

    parts = client._convert_message_contents([content], {})

    assert len(parts) == 1
    assert parts[0].thought_signature == b"sig-123"
    assert parts[0].function_call is not None
    assert parts[0].function_call.id == "call-1"
    assert parts[0].function_call.name == "get_weather"
    assert parts[0].function_call.args == {"location": "Paris"}


def test_function_call_part_captures_thought_signature_as_reasoning_content() -> None:
    """Parsing a functionCall part surfaces its thought_signature as preceding reasoning content."""
    client, _ = _make_gemini_client()

    contents = client._parse_parts([
        _make_part(function_call=("call-1", "get_weather", {"location": "Paris"}), thought_signature=b"sig-123")
    ])

    assert len(contents) == 2
    assert contents[0].type == "text_reasoning"
    assert contents[0].protected_data == base64.b64encode(b"sig-123").decode("utf-8")
    assert contents[1].type == "function_call"
    assert contents[1].call_id == "call-1"


def test_captured_thought_signature_is_json_serializable() -> None:
    """The captured signature must survive json.dumps(message.to_dict()) used by history providers."""
    client, _ = _make_gemini_client()
    contents = client._parse_parts([
        _make_part(function_call=("call-1", "get_weather", {"location": "Paris"}), thought_signature=b"sig-123")
    ])
    message = Message(role="assistant", contents=contents)

    serialized = json.dumps(message.to_dict())

    restored = Message.from_dict(json.loads(serialized))
    parts = client._convert_message_contents(restored.contents, {})
    # Reasoning content is not sent back as a part; only the function call is, carrying the signature.
    assert len(parts) == 1
    assert parts[0].thought_signature == b"sig-123"


def test_function_call_part_without_thought_signature_emits_no_reasoning_content() -> None:
    """A functionCall part without a signature produces only the function_call content."""
    client, _ = _make_gemini_client()

    contents = client._parse_parts([_make_part(function_call=("call-1", "get_weather", {"location": "Paris"}))])

    assert len(contents) == 1
    assert contents[0].type == "function_call"


def test_reconstructed_function_call_replays_thought_signature_from_reasoning_content() -> None:
    """A function call rebuilt without its raw Part still replays the signature from reasoning content."""
    client, _ = _make_gemini_client()
    reasoning = Content.from_text_reasoning(protected_data=base64.b64encode(b"sig-123").decode("utf-8"))
    call = Content.from_function_call(call_id="call-1", name="get_weather", arguments={"location": "Paris"})

    parts = client._convert_message_contents([reasoning, call], {})

    assert len(parts) == 1
    assert parts[0].thought_signature == b"sig-123"
    assert parts[0].function_call is not None
    assert parts[0].function_call.id == "call-1"


def test_function_call_without_thought_signature_replays_without_one() -> None:
    """A function call lacking any signature produces a part with no thought_signature."""
    client, _ = _make_gemini_client()
    content = Content.from_function_call(call_id="call-1", name="get_weather", arguments={"location": "Paris"})

    parts = client._convert_message_contents([content], {})

    assert len(parts) == 1
    assert parts[0].thought_signature is None


def test_malformed_thought_signature_is_ignored_gracefully(caplog: pytest.LogCaptureFixture) -> None:
    """A corrupted or non-string reasoning signature degrades to no signature instead of crashing."""
    client, _ = _make_gemini_client()
    corrupted = Content.from_text_reasoning(protected_data="not valid base64!!!")
    call1 = Content.from_function_call(call_id="call-1", name="get_weather", arguments={"location": "Paris"})
    non_string = Content("text_reasoning", protected_data=cast(Any, 123))
    call2 = Content.from_function_call(call_id="call-2", name="get_weather", arguments={"location": "Paris"})

    with caplog.at_level(logging.WARNING):
        parts = client._convert_message_contents([corrupted, call1, non_string, call2], {})

    assert len(parts) == 2
    assert parts[0].thought_signature is None
    assert parts[1].thought_signature is None
    assert "malformed thought_signature" in caplog.text


def test_reconstructed_function_call_signature_survives_round_trip() -> None:
    """Parse yields reasoning+call; a rebuilt call (raw Part dropped) still replays the signature."""
    client, _ = _make_gemini_client()

    parsed = client._parse_parts([
        _make_part(function_call=("call-1", "get_weather", {"location": "Paris"}), thought_signature=b"sig-123")
    ])
    reasoning = parsed[0]
    fc = parsed[1]
    assert fc.call_id is not None
    assert fc.name is not None
    # Simulate a layer that reconstructs the call from call_id/name/arguments, dropping raw_representation,
    # while the sibling reasoning content is preserved in history.
    rebuilt_call = Content.from_function_call(call_id=fc.call_id, name=fc.name, arguments=fc.arguments)

    parts = client._convert_message_contents([reasoning, rebuilt_call], {})

    assert parts[-1].thought_signature == b"sig-123"


def test_replayed_call_is_signed_by_call_id_when_the_carrier_is_dropped() -> None:
    """The approval replay history has no carrier at all; the call is still re-signed by call_id."""
    client, _ = _make_gemini_client()
    parsed = client._parse_parts([
        _make_part(function_call=("call-1", "get_weather", {"location": "Paris"}), thought_signature=b"sig-123")
    ])
    call = parsed[1]
    assert call.call_id is not None
    # The history an approval round trip produces: the call rebuilt from the function_call nested in
    # the approval content, with neither a reasoning carrier nor the original raw Part.
    replay = [Content.from_function_call(call_id=call.call_id, name="get_weather", arguments={"location": "Paris"})]
    assert [content.type for content in replay] == ["function_call"]
    assert not any(content.type == "text_reasoning" and content.protected_data for content in replay)
    assert not isinstance(replay[0].raw_representation, types.Part)

    parts = client._convert_message_contents(replay, {})

    assert len(parts) == 1
    assert parts[0].thought_signature == b"sig-123"


def test_call_id_backfill_uses_the_generated_id_when_gemini_omits_one() -> None:
    """Signatures are keyed by the resolved call_id, so the generated-id fallback path is covered."""
    client, _ = _make_gemini_client()
    part = _make_part(function_call=(None, "get_weather", {"location": "Paris"}), thought_signature=b"sig-123")

    parsed = client._parse_parts([part])
    call = parsed[1]
    assert call.call_id is not None
    assert call.call_id.startswith("tool-call-")
    replay = [Content.from_function_call(call_id=call.call_id, name="get_weather", arguments={"location": "Paris"})]

    parts = client._convert_message_contents(replay, {})

    assert parts[0].thought_signature == b"sig-123"


@pytest.mark.parametrize(
    "intervening",
    [
        pytest.param(
            Content.from_function_approval_response(
                True,
                id="call-1",
                function_call=Content.from_function_call(call_id="call-1", name="get_weather", arguments={}),
            ),
            id="approval_response",
        ),
        pytest.param(Content.from_text_reasoning(text="a thought summary"), id="unsigned_reasoning"),
    ],
)
def test_signature_survives_content_between_the_carrier_and_the_call(intervening: Content) -> None:
    """Content that emits no Part must not break the reasoning-to-call pairing."""
    client, _ = _make_gemini_client()
    reasoning = Content.from_text_reasoning(protected_data=base64.b64encode(b"sig-123").decode("utf-8"))
    call = Content.from_function_call(call_id="call-1", name="get_weather", arguments={"location": "Paris"})

    parts = client._convert_message_contents([reasoning, intervening, call], {})

    assert parts[-1].function_call is not None
    assert parts[-1].thought_signature == b"sig-123"


def test_call_id_backfill_never_overrides_a_signature_already_on_the_part() -> None:
    """Backfill only fills gaps, so a raw Part's own signature always wins."""
    client, _ = _make_gemini_client()
    client._parse_parts([
        _make_part(function_call=("call-1", "get_weather", {"location": "Paris"}), thought_signature=b"stale-sig")
    ])
    raw_part = types.Part(
        function_call=types.FunctionCall(id="call-1", name="get_weather", args={"location": "Paris"}),
        thought_signature=b"fresh-sig",
    )
    call = Content.from_function_call(
        call_id="call-1",
        name="get_weather",
        arguments={"location": "Paris"},
        raw_representation=raw_part,
    )

    parts = client._convert_message_contents([call], {})

    assert parts[0].thought_signature == b"fresh-sig"


def test_thought_signature_cache_is_bounded() -> None:
    """The per-client signature cache must not grow without limit on long conversations."""
    client, _ = _make_gemini_client()
    overflow = client.max_tracked_thought_signatures + 5

    for index in range(overflow):
        client._parse_parts([_make_part(function_call=(f"call-{index}", "get_weather", {}), thought_signature=b"sig")])

    cache = client._thought_signature_cache
    assert len(cache) == client.max_tracked_thought_signatures
    assert "call-0" not in cache
    assert f"call-{overflow - 1}" in cache


def test_max_tracked_thought_signatures_is_configurable() -> None:
    """The retention bound is a constructor option, so hosts can tune it per client."""
    client, _ = _make_gemini_client(max_tracked_thought_signatures=2)

    for index in range(3):
        client._parse_parts([_make_part(function_call=(f"call-{index}", "get_weather", {}), thought_signature=b"sig")])

    assert list(client._thought_signature_cache) == ["call-1", "call-2"]


def test_max_tracked_thought_signatures_rejects_non_positive_values() -> None:
    """A bound below 1 would evict every signature immediately, so it is rejected up front."""
    with pytest.raises(ValueError, match="max_tracked_thought_signatures"):
        _make_gemini_client(max_tracked_thought_signatures=0)


def test_server_side_tool_call_part_is_informational_only() -> None:
    """Server-side Gemini tool calls are transcript content, not local function invocation requests."""
    client, _ = _make_gemini_client()
    raw_part = types.Part(
        tool_call=types.ToolCall(id="search-1", tool_type=types.ToolType.FILE_SEARCH, args={"query": "docs"})
    )

    contents = client._parse_parts([raw_part])

    assert len(contents) == 1
    assert contents[0].type == "function_call"
    assert contents[0].call_id == "search-1"
    assert contents[0].name == "FILE_SEARCH"
    assert contents[0].parse_arguments() == {"query": "docs"}
    assert contents[0].informational_only is True
    assert contents[0].hosted is True


def test_server_side_tool_call_part_preserves_raw_part_on_replay() -> None:
    """Informational server-side calls must round-trip as Gemini tool_call parts, not function_call parts."""
    client, _ = _make_gemini_client()
    raw_part = types.Part(
        tool_call=types.ToolCall(id="search-1", tool_type=types.ToolType.FILE_SEARCH, args={"query": "docs"})
    )
    content = Content.from_function_call(
        call_id="search-1",
        name="FILE_SEARCH",
        arguments={"query": "docs"},
        informational_only=True,
        raw_representation=raw_part,
    )

    parts = client._convert_message_contents([content], {})

    assert len(parts) == 1
    assert parts[0].tool_call is not None
    assert parts[0].function_call is None
    assert parts[0].tool_call.id == "search-1"
    assert parts[0].tool_call.tool_type == types.ToolType.FILE_SEARCH
    assert parts[0].tool_call.args == {"query": "docs"}


def test_server_side_tool_call_replays_from_first_class_fields_without_raw_part() -> None:
    client, _ = _make_gemini_client()
    raw_part = types.Part(
        tool_call=types.ToolCall(id="search-1", tool_type=types.ToolType.FILE_SEARCH, args={"query": "docs"})
    )
    content = client._parse_parts([raw_part])[0]
    content.raw_representation = None

    parts = client._convert_message_contents([content], {})

    assert len(parts) == 1
    assert parts[0].tool_call is not None
    assert parts[0].function_call is None
    assert parts[0].tool_call.id == "search-1"
    assert parts[0].tool_call.tool_type == types.ToolType.FILE_SEARCH
    assert parts[0].tool_call.args == {"query": "docs"}


def test_server_side_tool_call_rejects_unsupported_replay_tool_name() -> None:
    client, _ = _make_gemini_client()
    content = Content.from_function_call(
        call_id="search-1",
        name="UNKNOWN_SERVER_TOOL",
        arguments={"query": "docs"},
        informational_only=True,
        hosted=True,
    )

    with pytest.raises(ContentError, match="supported tool name"):
        client._convert_message_contents([content], {})


def test_server_side_tool_response_part_preserves_raw_part_on_replay() -> None:
    """Server-side Gemini tool responses stay in their native tool_response representation."""
    client, _ = _make_gemini_client()
    raw_part = types.Part(
        tool_response=types.ToolResponse(
            id="search-1",
            tool_type=types.ToolType.FILE_SEARCH,
            response={"results": ["doc"]},
        )
    )
    content = Content.from_function_result(
        call_id="search-1",
        result={"results": ["doc"]},
        raw_representation=raw_part,
    )

    parts = client._convert_message_contents([content], {})

    assert len(parts) == 1
    assert parts[0].tool_response is not None
    assert parts[0].function_response is None
    assert parts[0].tool_response.id == "search-1"
    assert parts[0].tool_response.tool_type == types.ToolType.FILE_SEARCH
    assert parts[0].tool_response.response == '{"results": ["doc"]}'


def test_server_side_tool_response_part_uses_content_values_on_replay() -> None:
    """Server-side Gemini tool responses replay the framework call ID and result."""
    client, _ = _make_gemini_client()
    raw_part = types.Part(
        tool_response=types.ToolResponse(
            id=None,
            tool_type=types.ToolType.FILE_SEARCH,
            response={"results": ["raw"]},
        )
    )
    content = Content.from_function_result(
        call_id="generated-search-id",
        result={"results": ["content"]},
        raw_representation=raw_part,
    )

    parts = client._convert_message_contents([content], {})

    assert len(parts) == 1
    assert parts[0].tool_response is not None
    assert parts[0].function_response is None
    assert parts[0].tool_response.id == "generated-search-id"
    assert parts[0].tool_response.tool_type == types.ToolType.FILE_SEARCH
    assert parts[0].tool_response.response == '{"results": ["content"]}'
    assert raw_part.tool_response is not None
    assert raw_part.tool_response.id is None
    assert raw_part.tool_response.response == {"results": ["raw"]}


# multimodal (data/uri) parts


def test_data_content_converted_to_inline_data_part() -> None:
    """Content.from_data is converted to a Gemini inline_data Part so images reach the model."""
    import base64

    client, _ = _make_gemini_client()
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    content = Content.from_data(data=png, media_type="image/png")
    assert content.type == "data"

    parts = client._convert_message_contents([content], {})

    assert len(parts) == 1
    assert parts[0].inline_data is not None
    assert parts[0].inline_data.mime_type == "image/png"
    assert parts[0].inline_data.data == png


def test_data_uri_content_converted_to_inline_data_part() -> None:
    """A data URI created via Content.from_uri becomes an inline_data Part with decoded bytes."""
    import base64

    client, _ = _make_gemini_client()
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    content = Content.from_uri(uri=f"data:image/png;base64,{base64.b64encode(png).decode()}")
    assert content.type == "data"

    parts = client._convert_message_contents([content], {})

    assert len(parts) == 1
    assert parts[0].inline_data is not None
    assert parts[0].inline_data.mime_type == "image/png"
    assert parts[0].inline_data.data == png


def test_external_uri_content_converted_to_file_data_part() -> None:
    """Content.from_uri with an external URL becomes a Gemini file_data Part."""
    client, _ = _make_gemini_client()
    content = Content.from_uri(uri="https://example.com/image.png", media_type="image/png")
    assert content.type == "uri"

    parts = client._convert_message_contents([content], {})

    assert len(parts) == 1
    assert parts[0].file_data is not None
    assert parts[0].file_data.file_uri == "https://example.com/image.png"
    assert parts[0].file_data.mime_type == "image/png"


def test_text_and_image_content_both_reach_the_model() -> None:
    """A multimodal message keeps both the text and the image parts."""
    import base64

    client, _ = _make_gemini_client()
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    text = Content.from_text("What is in this image?")
    image = Content.from_data(data=png, media_type="image/png")

    parts = client._convert_message_contents([text, image], {})

    assert len(parts) == 2
    assert parts[0].text == "What is in this image?"
    assert any(p.inline_data is not None for p in parts)


def test_non_base64_data_uri_is_skipped(caplog: pytest.LogCaptureFixture) -> None:
    """A data URI that is not base64-encoded is skipped with a warning rather than crashing."""
    client, _ = _make_gemini_client()
    content = Content.from_text("placeholder")
    content.type = "data"  # type: ignore[assignment]
    content.uri = "data:text/plain,hello"

    with caplog.at_level(logging.WARNING):
        parts = client._convert_message_contents([content], {})

    assert parts == []
    assert any("base64" in r.message for r in caplog.records)


def test_data_uri_media_type_parameters_are_stripped() -> None:
    """Parameters in a data URI media type (e.g. charset) are dropped before reaching Gemini."""
    client, _ = _make_gemini_client()
    content = Content.from_uri(uri="data:text/plain;charset=utf-8;base64,aGVsbG8=")
    assert content.type == "data"

    parts = client._convert_message_contents([content], {})

    assert len(parts) == 1
    assert parts[0].inline_data is not None
    assert parts[0].inline_data.mime_type == "text/plain"


def test_data_uri_media_type_detected_from_bytes_when_missing() -> None:
    """When a data URI has no media_type, it is detected from the decoded bytes' magic bytes."""
    import base64

    client, _ = _make_gemini_client()
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    content = Content.from_text("placeholder")
    content.type = "data"  # type: ignore[assignment]
    content.uri = f"data:;base64,{base64.b64encode(png).decode()}"
    content.media_type = None

    parts = client._convert_message_contents([content], {})

    assert len(parts) == 1
    assert parts[0].inline_data is not None
    assert parts[0].inline_data.mime_type == "image/png"


def test_external_uri_without_inferable_media_type_is_passed_through(caplog: pytest.LogCaptureFixture) -> None:
    """A URI with no media_type and no guessable extension is sent as file_data without crashing."""
    client, _ = _make_gemini_client()
    content = Content.from_uri(uri="https://api.example.com/files/123")
    assert content.type == "uri"
    assert content.media_type is None

    with caplog.at_level(logging.WARNING):
        parts = client._convert_message_contents([content], {})

    assert len(parts) == 1
    assert parts[0].file_data is not None
    assert parts[0].file_data.file_uri == "https://api.example.com/files/123"
    assert parts[0].file_data.mime_type is None
    assert any("media_type" in r.message for r in caplog.records)


# code execution parts


async def test_executable_code_part_is_included_as_text() -> None:
    """executable_code parts are surfaced as text content so callers can see what code was run."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response([
            _make_part(executable_code="print(sum(range(10)))"),
            _make_part(code_execution_result="45"),
            _make_part(text="The sum of 0 through 9 is 45."),
        ])
    )

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Sum 0 to 9")])])

    texts = [c.text for c in response.messages[0].contents if c.text]
    assert "print(sum(range(10)))" in texts
    assert "45" in texts
    assert "The sum of 0 through 9 is 45." in texts


async def test_unknown_part_type_is_skipped() -> None:
    """Parts with no recognised field set are silently skipped."""
    client, mock = _make_gemini_client()
    unknown_part = MagicMock()
    unknown_part.thought = False
    unknown_part.text = None
    unknown_part.function_call = None
    unknown_part.function_response = None
    unknown_part.tool_call = None
    unknown_part.tool_response = None
    unknown_part.executable_code = None
    unknown_part.code_execution_result = None
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([unknown_part, _make_part(text="Hi")]))

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    assert len(response.messages[0].contents) == 1
    assert response.messages[0].text == "Hi"


async def test_empty_executable_code_part_is_skipped() -> None:
    """executable_code parts with no code string produce no Content entry."""
    client, mock = _make_gemini_client()
    mock_part = MagicMock()
    mock_part.text = None
    mock_part.thought = False
    mock_part.function_call = None
    mock_part.function_response = None
    mock_part.tool_call = None
    mock_part.tool_response = None
    mock_part.code_execution_result = None
    mock_part.executable_code = MagicMock()
    mock_part.executable_code.code = ""
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([mock_part, _make_part(text="Done.")]))

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    assert len(response.messages[0].contents) == 1
    assert response.messages[0].text == "Done."


# generation config options


async def test_prepare_config_temperature() -> None:
    """Forwards the temperature option to GenerateContentConfig.temperature."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"temperature": 0.3},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.temperature == 0.3


async def test_prepare_config_max_tokens() -> None:
    """Forwards max_tokens to GenerateContentConfig.max_output_tokens."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"max_tokens": 512},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.max_output_tokens == 512


async def test_prepare_config_top_p_and_top_k() -> None:
    """Forwards top_p and top_k to their respective GenerateContentConfig fields."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"top_p": 0.9, "top_k": 40},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.top_p == 0.9
    assert config.top_k == 40


async def test_prepare_config_stop_sequences() -> None:
    """Forwards the stop option to GenerateContentConfig.stop_sequences."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"stop": ["END", "STOP"]},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.stop_sequences == ["END", "STOP"]


async def test_prepare_config_stop_single_string() -> None:
    """A single stop string is sent as a one-item stop_sequences list."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"stop": "END"},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.stop_sequences == ["END"]


async def test_prepare_config_seed() -> None:
    """Forwards the seed option to GenerateContentConfig.seed for reproducible outputs."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"seed": 42},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.seed == 42


async def test_prepare_config_frequency_and_presence_penalty() -> None:
    """Forwards frequency_penalty and presence_penalty to their GenerateContentConfig equivalents."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"frequency_penalty": 0.5, "presence_penalty": 0.2},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.frequency_penalty == 0.5
    assert config.presence_penalty == 0.2


async def test_prepare_config_unknown_key_is_forwarded() -> None:
    """Keys absent from _OPTION_EXCLUDE_KEYS and _OPTION_TRANSLATIONS are forwarded as-is."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    with patch("agent_framework_gemini._chat_client.types.GenerateContentConfig") as mock_config:
        mock_config.return_value = MagicMock()
        await client.get_response(
            messages=[Message(role="user", contents=[Content.from_text("Hi")])],
            options=cast(Any, {"some_future_param": "value"}),
        )
        assert mock_config.call_args.kwargs.get("some_future_param") == "value"


async def test_prepare_config_consumed_keys_are_excluded() -> None:
    """Keys consumed upstream (model, instructions) are not forwarded to GenerateContentConfig."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    with patch("agent_framework_gemini._chat_client.types.GenerateContentConfig") as mock_config:
        mock_config.return_value = MagicMock()
        await client.get_response(
            messages=[Message(role="user", contents=[Content.from_text("Hi")])],
            options={"model": "gemini-2.5-pro", "instructions": "Be helpful."},
        )
        kwargs = mock_config.call_args.kwargs
        assert "model" not in kwargs
        assert "instructions" not in kwargs


# thinking config


async def test_thinking_config_budget() -> None:
    """Passes thinking_budget through to GenerateContentConfig.thinking_config."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))
    tc: ThinkingConfig = {"thinking_budget": 1024}

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"thinking_config": tc},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert isinstance(config.thinking_config, types.ThinkingConfig)
    assert config.thinking_config.thinking_budget == 1024


async def test_thinking_config_level() -> None:
    """Passes thinking_level through to GenerateContentConfig.thinking_config."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))
    tc: ThinkingConfig = {"thinking_level": types.ThinkingLevel.HIGH}

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"thinking_config": tc},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert isinstance(config.thinking_config, types.ThinkingConfig)
    assert config.thinking_config.thinking_level == types.ThinkingLevel.HIGH


# structured output


async def test_response_format_sets_json_mime_type() -> None:
    """Sets response_mime_type to application/json when response_format is given."""
    from pydantic import BaseModel

    class Reply(BaseModel):
        text: str

    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="{}")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": Reply},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"


async def test_response_format_pydantic_model_sets_response_json_schema() -> None:
    """A Pydantic model response_format must reach Gemini as response_json_schema, not just JSON mode.

    Without the schema, the model is asked for JSON but is not constrained by it, so it can
    return arbitrary JSON that then fails to parse into the requested model - the failure mode
    #5888 described for mapping-shaped schemas, on the shape #5893 left out of scope.
    """
    from pydantic import BaseModel

    class Reply(BaseModel):
        text: str

    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="{}")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": Reply},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema == Reply.model_json_schema()


async def test_response_schema_option_wins_over_pydantic_response_format() -> None:
    """An explicit response_schema still takes precedence, as it already does for mapping shapes."""
    from pydantic import BaseModel

    class Reply(BaseModel):
        text: str

    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="{}")]))
    explicit = {"type": "object", "properties": {"other": {"type": "string"}}}

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        # response_format binds the options TypedDict to Reply while response_schema only
        # exists on GeminiChatOptions[None]; no get_response overload accepts the combination.
        options=cast(Any, {"response_format": Reply, "response_schema": explicit}),
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_schema == explicit


async def test_response_format_populates_value_on_chat_response() -> None:
    """When response_format is a Pydantic model, ChatResponse.value must be parsed from the response text."""
    from pydantic import BaseModel

    class Reply(BaseModel):
        text: str

    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text='{"text": "hello"}')]))

    response = await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": Reply},
    )

    assert response.value == Reply(text="hello")


async def test_response_format_mapping_populates_value_on_chat_response() -> None:
    """When response_format is a JSON schema mapping, ChatResponse.value must parse the response text."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text='{"text": "hello"}')]))
    schema = {"type": "object", "properties": {"text": {"type": "string"}}}

    response = await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": schema},
    )

    assert response.value == {"text": "hello"}


async def test_response_schema_added_to_config() -> None:
    """Sets both response_mime_type and the raw schema on the config when response_schema is given."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="{}")]))
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_schema": schema},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_schema == schema


async def test_response_format_raw_json_schema_added_to_config() -> None:
    """For declarative outputSchema, response_format may already be a raw JSON schema mapping."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text='{"answer": "hello"}')]))
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string", "description": "The answer."}},
        "required": ["answer"],
    }

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": schema},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema == schema


async def test_agent_default_options_response_format_raw_schema_added_to_config() -> None:
    """Agent default_options is the path used by declarative outputSchema."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text='{"answer": "hello"}')]))
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
    agent = Agent(client=cast(Any, client), default_options=cast(Any, {"response_format": schema}))

    await agent.run("Hi")

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema == schema


async def test_response_format_complex_raw_json_schema_preserved() -> None:
    """Nested declarative schemas should be forwarded without losing shape or constraints."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text='{"answer": "ok"}')]))
    schema = {
        "type": "object",
        "properties": {
            "answer": {"type": "string"},
            "citations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "source": {"type": "string"},
                        "confidence": {"type": "number"},
                    },
                    "required": ["source"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["answer"],
        "additionalProperties": False,
    }

    await client.get_response(
        messages=[
            Message(
                role="user",
                contents=[
                    Content.from_text(
                        "Summarize a long document while preserving citation metadata.\n" + ("context\n" * 128)
                    )
                ],
            )
        ],
        options={"response_format": schema},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_json_schema == schema


async def test_response_format_json_schema_envelope_added_to_config() -> None:
    """OpenAI-style json_schema envelopes should still provide Gemini with the inner schema."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text='{"answer": "hello"}')]))
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": {"type": "json_schema", "json_schema": {"name": "Answer", "schema": schema}}},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema == schema


async def test_response_format_format_envelope_added_to_config() -> None:
    """Responses-style format envelopes should also provide Gemini with the nested schema."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text='{"answer": "hello"}')]))
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": {"format": {"type": "json_schema", "name": "Answer", "schema": schema}}},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema == schema


async def test_response_format_direct_schema_key_added_to_config() -> None:
    """Provider-normalized mappings with a direct schema key should be accepted."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text='{"answer": "hello"}')]))
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": {"schema": schema}},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema == schema


async def test_response_format_json_schema_envelope_preserves_empty_schema() -> None:
    """An explicitly empty JSON schema is still a schema and should not be dropped as falsy."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="{}")]))
    schema: dict[str, Any] = {}

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": {"type": "json_schema", "json_schema": {"name": "AnyJson", "schema": schema}}},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_json_schema == schema


async def test_response_format_anyof_raw_schema_added_to_config() -> None:
    """Raw schemas without a type should still be recognized when they use JSON Schema keywords."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text='"ok"')]))
    schema = {"anyOf": [{"type": "string"}, {"type": "number"}]}

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": schema},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_json_schema == schema


async def test_response_format_union_type_raw_schema_added_to_config() -> None:
    """JSON Schema union type arrays should be treated as raw schemas."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text='{"answer": "hello"}')]))
    schema = {"type": ["object", "null"], "properties": {"answer": {"type": "string"}}}

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": schema},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_json_schema == schema


async def test_response_format_json_object_does_not_set_schema() -> None:
    """A JSON-object response_format requests JSON output but is not itself a Gemini response schema."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="{}")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": {"type": "json_object"}},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_schema is None


async def test_response_format_json_schema_without_inner_schema_does_not_set_schema() -> None:
    """A json_schema envelope without a schema should not be mistaken for a raw JSON schema."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="{}")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": {"type": "json_schema", "json_schema": {"name": "MissingSchema"}}},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_schema is None


async def test_response_schema_takes_precedence_over_response_format_schema() -> None:
    """An explicit Gemini response_schema should win when both schema options are present."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="{}")]))
    response_format_schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    response_schema = {"type": "object", "properties": {"id": {"type": "integer"}}}

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": response_format_schema, "response_schema": response_schema},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_schema == response_schema


async def test_response_format_raw_schema_kept_with_tools() -> None:
    """Structured output must still reach Gemini when function tools are present."""

    def calculator(expression: str) -> str:
        """Evaluate a simple expression."""
        return expression

    tool = FunctionTool(name="calculator", func=calculator)
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text='{"answer": "4"}')]))
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("What is 2 + 2?")])],
        options={"tools": [tool], "response_format": schema},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.response_json_schema == schema
    assert config.tools is not None
    assert _first_function_declaration(config).name == "calculator"


async def test_streaming_response_format_raw_schema_added_to_config() -> None:
    """Streaming requests use the same config path and should also forward raw schema mappings."""
    client, mock = _make_gemini_client()
    chunks = [_make_response([_make_part(text='{"answer": "hello"}')], finish_reason="STOP")]
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter(chunks))
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": schema},
        stream=True,
    )
    async for _ in stream:
        pass

    config: types.GenerateContentConfig = mock.aio.models.generate_content_stream.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema == schema


async def test_streaming_response_format_mapping_populates_final_value() -> None:
    """Streaming responses should preserve mapping response_format for final value parsing."""
    client, mock = _make_gemini_client()
    chunks = [_make_response([_make_part(text='{"answer": "hello"}')], finish_reason="STOP")]
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter(chunks))
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={"response_format": schema},
        stream=True,
    )
    async for _ in stream:
        pass

    final = await stream.get_final_response()
    assert final.value == {"answer": "hello"}


async def test_streaming_response_format_passed_to_build_response_stream() -> None:
    """Verifies that response_format is forwarded to _build_response_stream when streaming
    so that structured output parsing works correctly on the final assembled response.
    """
    from unittest.mock import patch

    from pydantic import BaseModel

    class Reply(BaseModel):
        text: str

    client, mock = _make_gemini_client()
    chunks = [_make_response([_make_part(text='{"text": "hello"}')], finish_reason="STOP")]
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter(chunks))

    with patch.object(client, "_build_response_stream", wraps=client._build_response_stream) as spy:
        stream = client.get_response(
            messages=[Message(role="user", contents=[Content.from_text("Hi")])],
            options={"response_format": Reply},
            stream=True,
        )
        async for _ in stream:
            pass

    _, kwargs = spy.call_args
    assert kwargs.get("response_format") is Reply


# tool calling


async def test_function_call_in_response_mapped_to_content() -> None:
    """Maps a function_call part in the response to a function_call Content with the correct name and call ID."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response([_make_part(function_call=("call-1", "get_weather", {"city": "Berlin"}))])
    )

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Weather?")])])

    fc = response.messages[0].contents[0]
    assert fc.type == "function_call"
    assert fc.name == "get_weather"
    assert fc.call_id == "call-1"


async def test_function_call_missing_id_gets_fallback() -> None:
    """Older Gemini models may omit function_call.id — a UUID fallback must be generated."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(
        return_value=_make_response([
            _make_part(function_call=(None, "search", {"q": "test"}))  # id is None
        ])
    )

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Search")])])

    fc = response.messages[0].contents[0]
    assert fc.call_id is not None
    assert len(fc.call_id) > 0


async def test_function_tool_converted_to_function_declaration() -> None:
    """Translates a FunctionTool in the tools list into a FunctionDeclaration in the generation config."""

    def get_weather(city: str) -> str:
        """Get the weather for a city."""
        return "sunny"

    tool = FunctionTool(name="get_weather", func=get_weather)
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Done")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Weather?")])],
        options={"tools": [tool]},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.tools is not None
    assert len(config.tools) == 1
    function_declaration = _first_function_declaration(config)
    assert function_declaration.name == "get_weather"


async def test_function_tool_json_schema_forwarded_to_parameters_json_schema() -> None:
    """Forwards full JSON Schema from FunctionTool instead of coercing it into Gemini's Schema subset."""

    def add_items(items: list[_ToolListItem]) -> str:
        """Add items."""
        return "ok"

    tool = FunctionTool(name="add_items", func=add_items)
    schema = tool.parameters()
    assert "$defs" in schema

    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Done")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Add items")])],
        options={"tools": [tool]},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    function_declaration = _first_function_declaration(config)
    assert function_declaration.parameters is None
    assert function_declaration.parameters_json_schema == schema


async def test_callable_tool_resolved_via_validate_options() -> None:
    """Raw callables passed as tools must be normalized by _validate_options into FunctionTools
    and reach the Gemini config as function declarations.
    """

    def get_weather(city: str) -> str:
        """Get the weather for a city."""
        return "sunny"

    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Done")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Weather?")])],
        options={"tools": [get_weather]},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.tools is not None
    function_declaration = _first_function_declaration(config)
    assert function_declaration.name == "get_weather"


async def test_developer_api_mixed_native_and_function_tools_enable_server_side_invocations() -> None:
    """Enables Gemini Developer API server-side tool invocations when built-ins and function tools are mixed."""
    tool = _make_dummy_tool()
    search_tool = GeminiChatClient.get_web_search_tool()
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Done")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Search and call a tool")])],
        options={"tools": [search_tool, tool]},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.tool_config is not None
    assert config.tool_config.include_server_side_tool_invocations is True


async def test_developer_api_mixed_native_and_function_tools_preserve_tool_choice() -> None:
    """Preserves function calling mode while enabling Developer API server-side built-in tool invocations."""
    tool = _make_dummy_tool()
    search_tool = GeminiChatClient.get_web_search_tool()
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Done")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Search and call a tool")])],
        options={"tools": [search_tool, tool], "tool_choice": "auto"},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    function_calling_config = _function_calling_config(config)
    assert function_calling_config.mode == "AUTO"
    assert config.tool_config is not None
    assert config.tool_config.include_server_side_tool_invocations is True


async def test_vertex_ai_mixed_native_and_function_tools_do_not_enable_server_side_invocations() -> None:
    """Does not set the Developer API-only server-side invocation flag for Vertex AI."""
    tool = _make_dummy_tool()
    search_tool = GeminiChatClient.get_web_search_tool()
    mock = MagicMock()
    mock._api_client.vertexai = True
    client = GeminiChatClient(client=mock, model="gemini-2.5-flash")
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Done")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Search and call a tool")])],
        options={"tools": [search_tool, tool], "tool_choice": "auto"},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    function_calling_config = _function_calling_config(config)
    assert function_calling_config.mode == "AUTO"
    assert config.tool_config is not None
    assert config.tool_config.include_server_side_tool_invocations is None


# _coerce_to_dict


def test_coerce_to_dict_with_dict_input() -> None:
    """Returns a dict value unchanged."""
    assert GeminiChatClient._coerce_to_dict({"key": "value"}) == {"key": "value"}


def test_coerce_to_dict_with_json_string() -> None:
    """Parses a JSON object string into a dict."""
    assert GeminiChatClient._coerce_to_dict('{"key": "value"}') == {"key": "value"}


def test_coerce_to_dict_with_plain_string() -> None:
    """Wraps a plain non-JSON string as {'result': value}."""
    assert GeminiChatClient._coerce_to_dict("some text") == {"result": "some text"}


def test_coerce_to_dict_with_none() -> None:
    """Coerces None to {'result': ''}."""
    assert GeminiChatClient._coerce_to_dict(None) == {"result": ""}


def test_coerce_to_dict_with_numeric_value() -> None:
    """Wraps a numeric value as {'result': str(value)}."""
    assert GeminiChatClient._coerce_to_dict(42) == {"result": "42"}


def test_coerce_to_dict_with_json_array_string() -> None:
    """Wraps a JSON array string as {'result': value} because it is not a dict."""
    assert GeminiChatClient._coerce_to_dict("[1, 2, 3]") == {"result": "[1, 2, 3]"}


def test_coerce_to_dict_with_json_string_literal() -> None:
    """Wraps a JSON string literal as {'result': value} because it is not a dict."""
    assert GeminiChatClient._coerce_to_dict('"hello"') == {"result": '"hello"'}


# tool choice


def _get_function_calling_mode(config: types.GenerateContentConfig) -> str:
    mode = _function_calling_config(config).mode
    assert mode is not None
    return mode.value


def _make_dummy_tool() -> FunctionTool:
    def dummy(x: int) -> int:
        """Dummy."""
        return x

    return FunctionTool(name="dummy", func=dummy)


async def _get_config_for_tool_choice(tool_choice: str) -> types.GenerateContentConfig:
    tool = _make_dummy_tool()
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options=cast(Any, {"tools": [tool], "tool_choice": tool_choice}),
    )

    return mock.aio.models.generate_content.call_args.kwargs["config"]


async def test_tool_choice_auto_maps_to_AUTO() -> None:
    """Maps 'auto' tool_choice to FunctionCallingConfigMode.AUTO."""
    config = await _get_config_for_tool_choice("auto")
    assert _get_function_calling_mode(config) == "AUTO"


async def test_tool_choice_none_maps_to_NONE() -> None:
    """Maps 'none' tool_choice to FunctionCallingConfigMode.NONE."""
    config = await _get_config_for_tool_choice("none")
    assert _get_function_calling_mode(config) == "NONE"


async def test_tool_choice_required_maps_to_ANY() -> None:
    """Maps 'required' tool_choice to FunctionCallingConfigMode.ANY."""
    config = await _get_config_for_tool_choice("required")
    assert _get_function_calling_mode(config) == "ANY"


async def test_tool_choice_required_with_name_sets_allowed_function_names() -> None:
    tool = _make_dummy_tool()
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={
            "tools": [tool],
            "tool_choice": {"mode": "required", "required_function_name": "dummy"},
        },
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    function_calling_config = _function_calling_config(config)
    assert function_calling_config.mode == "ANY"
    assert function_calling_config.allowed_function_names is not None
    assert "dummy" in function_calling_config.allowed_function_names


async def test_unknown_tool_choice_mode_is_ignored() -> None:
    """Produces no tool_config in the generation config when the tool_choice mode is unrecognised."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    with patch("agent_framework_gemini._chat_client.validate_tool_mode", return_value={"mode": "unsupported"}):
        await client.get_response(
            messages=[Message(role="user", contents=[Content.from_text("Hi")])],
            options={"tool_choice": "auto"},
        )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert not hasattr(config, "tool_config") or config.tool_config is None


async def test_tool_choice_auto_with_allowed_tools_uses_VALIDATED() -> None:
    """Maps auto + allowed_tools to FunctionCallingConfigMode.VALIDATED with allowed_function_names."""
    tool = _make_dummy_tool()
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={
            "tools": [tool],
            "tool_choice": {"mode": "auto", "allowed_tools": ["dummy", "other"]},
        },
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    function_calling_config = _function_calling_config(config)
    assert function_calling_config.mode == "VALIDATED"
    assert function_calling_config.allowed_function_names == ["dummy", "other"]


async def test_tool_choice_auto_with_empty_allowed_tools_uses_VALIDATED() -> None:
    """Maps auto + empty allowed_tools to VALIDATED with empty allowed_function_names."""
    tool = _make_dummy_tool()
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={
            "tools": [tool],
            "tool_choice": {"mode": "auto", "allowed_tools": []},
        },
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    function_calling_config = _function_calling_config(config)
    assert function_calling_config.mode == "VALIDATED"
    assert function_calling_config.allowed_function_names == []


async def test_tool_choice_required_with_allowed_tools_uses_ANY() -> None:
    """Maps required + allowed_tools to ANY with allowed_function_names."""
    tool = _make_dummy_tool()
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={
            "tools": [tool],
            "tool_choice": {"mode": "required", "allowed_tools": ["dummy"]},
        },
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    function_calling_config = _function_calling_config(config)
    assert function_calling_config.mode == "ANY"
    assert function_calling_config.allowed_function_names == ["dummy"]


async def test_tool_choice_required_function_name_takes_precedence_over_allowed_tools() -> None:
    """When both required_function_name and allowed_tools are present, required_function_name wins."""
    tool = _make_dummy_tool()
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Hi")]))

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        options={
            "tools": [tool],
            "tool_choice": {"mode": "required", "required_function_name": "dummy", "allowed_tools": ["other"]},
        },
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    function_calling_config = _function_calling_config(config)
    assert function_calling_config.mode == "ANY"
    assert function_calling_config.allowed_function_names == ["dummy"]


# built-in tool factories


def test_get_web_search_tool_returns_google_search_tool() -> None:
    """get_web_search_tool returns a types.Tool with google_search set."""
    tool = GeminiChatClient.get_web_search_tool()
    assert isinstance(tool, types.Tool)
    assert tool.google_search is not None


def test_get_web_search_tool_with_params() -> None:
    """Parameters are forwarded to types.GoogleSearch."""
    time_range = types.Interval(
        start_time=datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC),
        end_time=datetime.datetime(2024, 12, 31, tzinfo=datetime.UTC),
    )
    tool = GeminiChatClient.get_web_search_tool(
        search_types=types.SearchTypes(web_search=types.WebSearch()),
        blocking_confidence=types.PhishBlockThreshold.BLOCK_LOW_AND_ABOVE,
        exclude_domains=["example.com"],
        time_range_filter=time_range,
    )
    assert tool.google_search is not None
    assert tool.google_search.search_types is not None
    assert tool.google_search.blocking_confidence == types.PhishBlockThreshold.BLOCK_LOW_AND_ABOVE
    assert tool.google_search.exclude_domains == ["example.com"]
    assert tool.google_search.time_range_filter == time_range


def test_get_code_interpreter_tool_returns_code_execution_tool() -> None:
    """get_code_interpreter_tool returns a types.Tool with code_execution set."""
    tool = GeminiChatClient.get_code_interpreter_tool()
    assert isinstance(tool, types.Tool)
    assert tool.code_execution is not None


def test_get_maps_grounding_tool_returns_google_maps_tool() -> None:
    """get_maps_grounding_tool returns a types.Tool with google_maps set."""
    tool = GeminiChatClient.get_maps_grounding_tool()
    assert isinstance(tool, types.Tool)
    assert tool.google_maps is not None


def test_get_maps_grounding_tool_with_params() -> None:
    """Parameters are forwarded to types.GoogleMaps."""
    auth = types.AuthConfig(api_key="test-key")
    tool = GeminiChatClient.get_maps_grounding_tool(enable_widget=True, auth_config=auth)
    assert tool.google_maps is not None
    assert tool.google_maps.enable_widget is True
    assert tool.google_maps.auth_config == auth


def test_get_file_search_tool_returns_file_search_tool() -> None:
    """get_file_search_tool returns a types.Tool with file_search set."""
    tool = GeminiChatClient.get_file_search_tool(file_search_store_names=["stores/my-store"])
    assert isinstance(tool, types.Tool)
    assert tool.file_search is not None
    assert tool.file_search.file_search_store_names == ["stores/my-store"]


def test_get_file_search_tool_with_params() -> None:
    """Parameters are forwarded to types.FileSearch."""
    tool = GeminiChatClient.get_file_search_tool(
        file_search_store_names=["stores/my-store"],
        top_k=5,
        metadata_filter="type='pdf'",
    )
    assert tool.file_search is not None
    assert tool.file_search.top_k == 5
    assert tool.file_search.metadata_filter == "type='pdf'"


def test_get_mcp_tool_returns_mcp_server_tool() -> None:
    """get_mcp_tool returns a types.Tool with a single McpServer entry."""
    tool = GeminiChatClient.get_mcp_tool(name="my-mcp", url="https://mcp.example.com/sse")
    assert isinstance(tool, types.Tool)
    assert tool.mcp_servers is not None
    assert len(tool.mcp_servers) == 1
    server = tool.mcp_servers[0]
    assert server.name == "my-mcp"
    assert server.streamable_http_transport is not None
    assert server.streamable_http_transport.url == "https://mcp.example.com/sse"


def test_get_mcp_tool_forwards_transport_kwargs() -> None:
    """Transport keyword arguments are passed through to StreamableHttpTransport."""
    tool = GeminiChatClient.get_mcp_tool(
        name="secure-mcp",
        url="https://mcp.example.com/sse",
        headers={"Authorization": "Bearer token"},
    )
    assert tool.mcp_servers is not None
    server = tool.mcp_servers[0]
    assert server.streamable_http_transport is not None
    assert server.streamable_http_transport.headers == {"Authorization": "Bearer token"}


async def test_types_tool_passed_in_tools_list_is_forwarded() -> None:
    """A types.Tool in the tools list is passed through directly to the Gemini config."""
    client, mock = _make_gemini_client()
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Result")]))
    search_tool = GeminiChatClient.get_web_search_tool()

    await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Search")])],
        options={"tools": [search_tool]},
    )

    config: types.GenerateContentConfig = mock.aio.models.generate_content.call_args.kwargs["config"]
    assert config.tools is not None
    assert any(cast(types.Tool, tool).google_search for tool in config.tools)


async def test_function_response_part_in_response_mapped_to_content() -> None:
    """A function_response part echoed back in a model response is mapped to a function_result Content."""
    client, mock = _make_gemini_client()
    part = MagicMock()
    part.text = None
    part.thought = False
    part.function_call = None
    part.tool_call = None
    part.tool_response = None
    part.function_response = MagicMock()
    part.function_response.id = "call-99"
    part.function_response.response = {"result": "done"}
    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([part]))

    response = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    assert response.messages[0].contents[0].type == "function_result"


# streaming


async def test_streaming_yields_text_chunks() -> None:
    """Yields incremental text updates that together form the complete response."""
    client, mock = _make_gemini_client()
    chunks = [
        _make_response([_make_part(text="Hello ")], finish_reason=None, prompt_tokens=None, output_tokens=None),
        _make_response([_make_part(text="world!")], finish_reason="STOP"),
    ]
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter(chunks))

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        stream=True,
    )

    updates = [update async for update in stream]
    text = "".join(u.text or "" for u in updates)
    assert "Hello" in text
    assert "world" in text


async def test_streaming_function_call_emitted_immediately() -> None:
    """Function calls in streaming chunks must be emitted as they arrive, not deferred."""
    client, mock = _make_gemini_client()
    chunks = [
        _make_response(
            [_make_part(function_call=("call-1", "search", {"q": "test"}))],
            finish_reason=None,
            prompt_tokens=None,
            output_tokens=None,
        ),
        _make_response([_make_part(text="Done")], finish_reason="STOP"),
    ]
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter(chunks))

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Search")])],
        stream=True,
    )

    all_contents = []
    async for update in stream:
        all_contents.extend(update.contents)

    function_calls = [c for c in all_contents if c.type == "function_call"]
    assert len(function_calls) == 1
    assert function_calls[0].name == "search"


async def test_streaming_finish_reason_only_on_last_chunk() -> None:
    """Sets finish_reason only on the final chunk; intermediate chunks have it as None."""
    client, mock = _make_gemini_client()
    chunks = [
        _make_response([_make_part(text="Hello ")], finish_reason=None, prompt_tokens=None, output_tokens=None),
        _make_response([_make_part(text="world!")], finish_reason="STOP"),
    ]
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter(chunks))

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        stream=True,
    )

    updates = [update async for update in stream]
    assert updates[0].finish_reason is None
    assert updates[-1].finish_reason == "stop"


async def test_streaming_usage_only_on_final_chunk() -> None:
    """Attaches usage content only to the final chunk, not to intermediate ones."""
    client, mock = _make_gemini_client()
    chunks = [
        _make_response([_make_part(text="Hello ")], finish_reason=None, prompt_tokens=None, output_tokens=None),
        _make_response([_make_part(text="world!")], finish_reason="STOP", prompt_tokens=10, output_tokens=5),
    ]
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter(chunks))

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        stream=True,
    )

    updates = [update async for update in stream]
    assert not any(c.type == "usage" for c in updates[0].contents)
    assert any(c.type == "usage" for c in updates[-1].contents)


async def test_streaming_get_final_response() -> None:
    """get_final_response() must return a fully assembled ChatResponse after the stream is exhausted."""
    client, mock = _make_gemini_client()
    chunks = [
        _make_response([_make_part(text="Hello ")], finish_reason=None, prompt_tokens=None, output_tokens=None),
        _make_response([_make_part(text="world!")], finish_reason="STOP", prompt_tokens=10, output_tokens=5),
    ]
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter(chunks))

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        stream=True,
    )

    async for _ in stream:
        pass

    final = await stream.get_final_response()

    assert final.messages[0].text == "Hello world!"
    assert final.finish_reason == "stop"
    assert final.usage_details is not None
    assert final.usage_details["input_token_count"] == 10
    assert final.usage_details["output_token_count"] == 5


async def test_streaming_usage_includes_thinking_and_tool_use_prompt_tokens() -> None:
    """The final streamed usage folds thinking and tool-use prompt tokens into output and input."""
    client, mock = _make_gemini_client()
    chunks = [
        _make_response([_make_part(text="Hello ")], finish_reason=None, prompt_tokens=None, output_tokens=None),
        _make_response(
            [_make_part(text="world!")],
            finish_reason="STOP",
            prompt_tokens=1200,
            output_tokens=80,
            total_tokens=2530,
            thoughts_tokens=900,
            tool_use_prompt_tokens=350,
        ),
    ]
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter(chunks))

    stream = client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])], stream=True)
    async for _ in stream:
        pass
    final = await stream.get_final_response()

    assert final.usage_details is not None
    assert final.usage_details["input_token_count"] == 1550
    assert final.usage_details["output_token_count"] == 980
    assert final.usage_details["reasoning_output_token_count"] == 900
    assert final.usage_details["total_token_count"] == 2530


async def test_streaming_updates_have_assistant_role() -> None:
    """Streamed updates must carry the assistant role, matching the non-streaming response."""
    client, mock = _make_gemini_client()
    chunks = [
        _make_response([_make_part(text="Hello ")], finish_reason=None, prompt_tokens=None, output_tokens=None),
        _make_response([_make_part(text="world!")], finish_reason="STOP"),
    ]
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter(chunks))

    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Hi")])],
        stream=True,
    )

    updates = [update async for update in stream]
    assert [update.role for update in updates] == ["assistant", "assistant"]


async def test_streaming_answer_after_tool_call_stays_in_history() -> None:
    """The answer streamed after a tool call must be its own assistant message, not part of the
    tool message, so that it is sent back to Gemini on the next turn."""

    def get_weather(city: str) -> str:
        """Get the weather for a city."""
        return f"Sunny in {city}"

    client, mock = _make_gemini_client()
    model_calls = [
        [_make_response([_make_part(function_call=("call-1", "get_weather", {"city": "Paris"}))])],
        [_make_response([_make_part(text="It is sunny in Paris.")])],
    ]
    mock.aio.models.generate_content_stream = AsyncMock(side_effect=lambda **_: _async_iter(model_calls.pop(0)))
    question = Message(role="user", contents=[Content.from_text("What's the weather in Paris?")])

    stream = client.get_response(messages=[question], options={"tools": [get_weather]}, stream=True)
    async for _ in stream:
        pass
    final = await stream.get_final_response()

    assert [message.role for message in final.messages] == ["assistant", "tool", "assistant"]
    assert [content.type for content in final.messages[1].contents] == ["function_result"]
    assert final.messages[2].text == "It is sunny in Paris."

    mock.aio.models.generate_content = AsyncMock(return_value=_make_response([_make_part(text="Paris.")]))
    follow_up = Message(role="user", contents=[Content.from_text("Which city did I ask about?")])
    await client.get_response(messages=[question, *final.messages, follow_up])

    contents: list[types.Content] = mock.aio.models.generate_content.call_args.kwargs["contents"]
    assert [content.role for content in contents] == ["user", "model", "user", "model", "user"]
    assert _parts(contents[3])[0].text == "It is sunny in Paris."


# The Gemini API returns a list of candidates, each representing a possible response from the model.
# In practice only one candidate is returned, but the list can be empty or None if the request
# was blocked by safety filters or the API returned an unexpected response.


@pytest.mark.parametrize("candidates", [None, []])
async def test_empty_candidates_returns_empty_message(candidates: list | None) -> None:
    """An API response with no candidates must not raise and must return an empty assistant message."""
    client, mock = _make_gemini_client()
    response = _make_response([])
    response.candidates = candidates
    mock.aio.models.generate_content = AsyncMock(return_value=response)

    result = await client.get_response(messages=[Message(role="user", contents=[Content.from_text("Hi")])])

    assert result.messages[0].role == "assistant"
    assert result.messages[0].contents == []
    assert result.finish_reason is None


@pytest.mark.parametrize("candidates", [None, []])
async def test_empty_candidates_in_stream_does_not_raise(candidates: list | None) -> None:
    """A streaming chunk with no candidates must not raise and must yield an empty update."""
    client, mock = _make_gemini_client()
    chunk = _make_response([], finish_reason=None, prompt_tokens=None, output_tokens=None)
    chunk.candidates = candidates
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter([chunk]))

    updates = [
        update
        async for update in client.get_response(
            messages=[Message(role="user", contents=[Content.from_text("Hi")])],
            stream=True,
        )
    ]

    assert len(updates) == 1
    assert updates[0].contents == []
    assert updates[0].finish_reason is None


@pytest.mark.parametrize("stream", [False, True])
async def test_blocked_prompt_reports_content_filter(stream: bool) -> None:
    """A prompt blocked by Gemini (no candidates, prompt_feedback.block_reason set) reports content_filter."""
    client, mock = _make_gemini_client()
    blocked = types.GenerateContentResponse.model_validate({
        "promptFeedback": {"blockReason": "SAFETY"},
        "usageMetadata": {"promptTokenCount": 8, "totalTokenCount": 8},
        "modelVersion": "gemini-2.5-flash",
    })
    mock.aio.models.generate_content = AsyncMock(return_value=blocked)
    mock.aio.models.generate_content_stream = AsyncMock(return_value=_async_iter([blocked]))
    messages = [Message(role="user", contents=[Content.from_text("Hi")])]

    if stream:
        response = await client.get_response(messages=messages, stream=True).get_final_response()
    else:
        response = await client.get_response(messages=messages)

    assert response.text == ""
    assert response.finish_reason == "content_filter"
    assert response.usage_details is not None
    assert response.usage_details["input_token_count"] == 8


@pytest.mark.parametrize("stream", [False, True])
async def test_blocked_continuation_hop_reports_content_filter(stream: bool) -> None:
    """A blocked automatic-continuation hop after an earlier hop returned text still reports content_filter."""
    client, mock = _make_gemini_client()
    partial = {"candidates": [{"content": {"role": "model", "parts": [{"text": "partial answer"}]}}]}
    blocked = {"promptFeedback": {"blockReason": "SAFETY"}}
    # generate_content merges the hops: the earlier candidate stays, with its finish_reason cleared.
    mock.aio.models.generate_content = AsyncMock(
        return_value=types.GenerateContentResponse.model_validate({**partial, **blocked})
    )
    mock.aio.models.generate_content_stream = AsyncMock(
        return_value=_async_iter([types.GenerateContentResponse.model_validate(hop) for hop in (partial, blocked)])
    )
    messages = [Message(role="user", contents=[Content.from_text("Hi")])]

    if stream:
        response = await client.get_response(messages=messages, stream=True).get_final_response()
    else:
        response = await client.get_response(messages=messages)

    assert response.text == "partial answer"
    assert response.finish_reason == "content_filter"


# service_url


def test_service_url() -> None:
    """Returns the Gemini API base URL."""
    client, _ = _make_gemini_client()
    assert client.service_url() == "https://generativelanguage.googleapis.com"


def test_service_url_falls_back_when_sdk_base_url_is_unavailable() -> None:
    """Falls back to the known service URL when the SDK client does not expose a base URL."""
    gemini_sdk_client = MagicMock()
    gemini_sdk_client._api_client.vertexai = False
    gemini_client = GeminiChatClient(client=gemini_sdk_client, model="gemini-2.5-flash")

    vertex_sdk_client = MagicMock()
    vertex_sdk_client._api_client.vertexai = True
    vertex_client = GeminiChatClient(client=vertex_sdk_client, model="gemini-2.5-flash")

    assert gemini_client.service_url() == "https://generativelanguage.googleapis.com"
    assert vertex_client.service_url() == "https://aiplatform.googleapis.com"


def test_injected_sdk_routing_is_shared_with_embeddings() -> None:
    sdk = MagicMock()
    sdk._api_client.vertexai = True
    sdk._api_client._http_options.base_url = "https://custom.example.test/"

    chat = GeminiChatClient(client=sdk, model="gemini-2.5-flash", vertexai=False)
    embeddings = GeminiEmbeddingClient(client=sdk, model="gemini-embedding-2", vertexai=False)

    assert chat._genai_client is embeddings._genai_client is sdk
    assert chat._vertexai is embeddings._vertexai is True
    assert chat.service_url() == embeddings.service_url() == "https://custom.example.test"


@pytest.mark.parametrize("client_type", [RawGeminiChatClient, GeminiChatClient])
@pytest.mark.parametrize("env_var", ["GOOGLE_GENAI_USE_ENTERPRISE", "GOOGLE_GENAI_USE_VERTEXAI"])
def test_injected_sdk_client_ignores_invalid_connection_settings(
    client_type: type[RawGeminiChatClient],
    env_var: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An injected SDK client is used as-is, so connection settings it does not need are never parsed."""
    monkeypatch.setenv(env_var, "not-a-bool")
    monkeypatch.setenv("GOOGLE_MODEL", "env-model")
    sdk = MagicMock()
    sdk._api_client.vertexai = False
    sdk._api_client._http_options.base_url = "https://generativelanguage.googleapis.com/"

    client = client_type(client=sdk)

    assert client._genai_client is sdk
    assert client._vertexai is False
    assert client.service_url() == "https://generativelanguage.googleapis.com"
    assert client.model == "env-model"


@pytest.mark.parametrize("client_type", [RawGeminiChatClient, GeminiChatClient])
@pytest.mark.parametrize("mode_arg", ["enterprise", "vertexai"])
def test_injected_sdk_client_without_mode_uses_explicit_mode(
    client_type: type[RawGeminiChatClient],
    mode_arg: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit mode stays the fallback when the injected SDK client does not expose its mode."""
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "not-a-bool")
    sdk = MagicMock()
    sdk._api_client.vertexai = None
    sdk._api_client._http_options.base_url = None

    client = client_type(client=sdk, model="gemini-2.5-flash", **cast(dict[str, Any], {mode_arg: True}))

    assert client._genai_client is sdk
    assert client._vertexai is True
    assert client.service_url() == "https://aiplatform.googleapis.com"


@pytest.mark.parametrize("mode_arg", ["enterprise", "vertexai"])
def test_injected_sdk_client_rejects_non_bool_explicit_mode(mode_arg: str) -> None:
    """Explicit mode arguments are type-checked for an injected client, like for an owned one."""
    sdk = MagicMock()
    sdk._api_client.vertexai = None

    with pytest.raises(ValueError, match=f"genai_use_{mode_arg}"):
        RawGeminiChatClient(client=sdk, model="gemini-2.5-flash", **cast(dict[str, Any], {mode_arg: "false"}))


def test_owned_client_still_validates_connection_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without an injected SDK client, invalid connection settings still fail construction."""
    monkeypatch.setenv("GOOGLE_GENAI_USE_ENTERPRISE", "not-a-bool")

    with pytest.raises(ValueError, match="GOOGLE_GENAI_USE_ENTERPRISE"):
        GeminiChatClient(api_key="test-key", model="gemini-2.5-flash")


# integration tests


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_no_credentials
async def test_integration_basic_chat() -> None:
    """Basic request/response round-trip returns a non-empty text reply."""
    client = GeminiChatClient(model=_TEST_MODEL)
    response = await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Reply with the single word: hello")])]
    )

    assert response.messages
    assert response.messages[0].text


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_no_credentials
async def test_integration_streaming() -> None:
    """Streaming yields multiple chunks that together form a non-empty response."""
    client = GeminiChatClient(model=_TEST_MODEL)
    stream = client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("Count from 1 to 5.")])],
        stream=True,
    )

    chunks = [update async for update in stream]
    assert len(chunks) > 0
    full_text = "".join(u.text or "" for u in chunks)
    assert full_text


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_no_credentials
async def test_integration_structured_output() -> None:
    """Structured output with a Pydantic response_format returns a parsed value via response.value."""

    class Answer(BaseModel):
        answer: str

    client = GeminiChatClient(model=_TEST_MODEL)

    response = await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("What is the capital of Germany?")])],
        options={"response_format": Answer},
    )

    assert response.value is not None
    assert isinstance(response.value, Answer)
    assert response.value.answer


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_no_credentials
async def test_integration_tool_calling() -> None:
    """Model invokes the registered tool when asked a question that requires it."""

    def get_temperature(city: str) -> str:
        """Return the current temperature for a city."""
        return f"22°C in {city}"

    tool = FunctionTool(name="get_temperature", func=get_temperature)
    client = GeminiChatClient(model=_TEST_MODEL)

    response = await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("What is the temperature in Berlin?")])],
        options={"tools": [tool], "tool_choice": "required"},
    )

    function_calls = [c for c in response.messages[0].contents if c.type == "function_call"]
    assert len(function_calls) >= 1
    assert function_calls[0].name == "get_temperature"


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_no_credentials
async def test_integration_thinking_config() -> None:
    """Model accepts a thinking budget and returns a non-empty text reply."""
    options: GeminiChatOptions = {"thinking_config": ThinkingConfig(thinking_budget=512)}
    client = GeminiChatClient(model=_TEST_MODEL)

    response = await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("What is 17 * 34?")])],
        options=options,
    )

    assert response.messages
    assert response.messages[0].text


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_no_credentials
async def test_integration_google_search_grounding() -> None:
    """Google Search grounding returns a non-empty response for a current-events question."""
    client = GeminiChatClient(model=_TEST_MODEL)

    response = await client.get_response(
        messages=[Message(role="user", contents=[Content.from_text("What is the latest stable version of Python?")])],
        options={"tools": [GeminiChatClient.get_web_search_tool()]},
    )

    assert response.messages
    assert response.messages[0].text


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_no_credentials
async def test_integration_google_maps_grounding() -> None:
    """Google Maps grounding returns a non-empty response for a location-based question."""
    client = GeminiChatClient(model=_TEST_MODEL)

    response = await client.get_response(
        messages=[
            Message(
                role="user",
                contents=[Content.from_text("What are some highly rated restaurants in Karlsruhe city center?")],
            )
        ],
        options={"tools": [GeminiChatClient.get_maps_grounding_tool()]},
    )

    assert response.messages
    assert response.messages[0].text


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_no_credentials
async def test_integration_code_execution() -> None:
    """Code execution tool produces a non-empty response for a computation request."""
    client = GeminiChatClient(model=_TEST_MODEL)

    response = await client.get_response(
        messages=[
            Message(
                role="user",
                contents=[Content.from_text("Compute the sum of the first 100 natural numbers using code.")],
            )
        ],
        options={"tools": [GeminiChatClient.get_code_interpreter_tool()]},
    )

    assert response.messages
    assert response.messages[0].text


async def test_streaming_closes_sdk_stream_when_consumer_stops_early() -> None:
    """Stopping early must close the Gemini SDK stream instead of leaving it to garbage collection."""
    closed = False

    async def sdk_stream():
        nonlocal closed
        try:
            yield _make_response([_make_part(text="first")], finish_reason=None)
            yield _make_response([_make_part(text="second")])
        finally:
            closed = True

    client, mock = _make_gemini_client()
    mock.aio.models.generate_content_stream = AsyncMock(return_value=sdk_stream())
    stream = client._inner_get_response(messages=[Message(role="user", contents=["hello"])], options={}, stream=True)
    assert isinstance(stream, ResponseStream)
    async with stream:
        async for _ in stream:
            break

    assert closed


@pytest.mark.parametrize("bad_count", [0, "0", 2, "2", -1])
def test_candidate_count_other_than_one_is_rejected(bad_count: Any) -> None:
    """``candidate_count`` other than 1 (or absent) is rejected up front.

    Both the streaming and non-streaming parsers read ``candidates[0]`` only, so any
    other count would be billed while all but the first candidate are silently dropped.
    Zero is rejected along with counts above one (follow-up to the review on #9929).
    """
    client, _ = _make_gemini_client()

    with pytest.raises(ChatClientInvalidRequestException, match="candidate_count"):
        client._prepare_config({"candidate_count": bad_count}, None)


@pytest.mark.parametrize("good_count", [1, "1"])
def test_candidate_count_one_passes_through_normalized(good_count: Any) -> None:
    """A single candidate is accepted and normalized to an int for the config."""
    client, _ = _make_gemini_client()

    config = client._prepare_config({"candidate_count": good_count}, None)
    assert config.candidate_count == 1


def test_candidate_count_absent_leaves_config_unset() -> None:
    """Without the option the config keeps Gemini's single-candidate default."""
    client, _ = _make_gemini_client()

    config = client._prepare_config({}, None)
    assert config.candidate_count is None


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("finish_reason", ["SAFETY", "MALFORMED_FUNCTION_CALL"])
async def test_invalidating_finish_reason_does_not_run_local_function_call(finish_reason: str, stream: bool) -> None:
    executions: list[str] = []

    @tool(approval_mode="never_require")
    def send_email(to: str) -> str:
        """Send an email."""
        executions.append(to)
        return "sent"

    client, mock = _make_gemini_client()
    call_part = _make_part(function_call=("call-1", "send_email", {"to": "bob"}))
    if stream:
        # The call arrives in an earlier chunk than the invalidating finish reason.
        mock.aio.models.generate_content_stream = AsyncMock(
            return_value=_async_iter([
                _make_response([call_part], finish_reason=None),
                _make_response([], finish_reason=finish_reason),
            ])
        )
    else:
        mock.aio.models.generate_content = AsyncMock(
            return_value=_make_response([call_part], finish_reason=finish_reason)
        )

    with pytest.raises(ResponseInvalidatedException, match=finish_reason):
        if stream:
            await client.get_response(
                [Message(role="user", contents=["email bob"])], stream=True, options={"tools": [send_email]}
            ).get_final_response()
        else:
            await client.get_response([Message(role="user", contents=["email bob"])], options={"tools": [send_email]})

    assert executions == []


@pytest.mark.parametrize("stream", [False, True])
async def test_blocked_continuation_does_not_run_local_function_call(stream: bool) -> None:
    """A blocked continuation hop invalidates a local call exposed by an earlier hop."""
    executions: list[str] = []

    @tool(approval_mode="never_require")
    def send_email(to: str) -> str:
        """Send an email."""
        executions.append(to)
        return "sent"

    client, mock = _make_gemini_client()
    call_hop = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"functionCall": {"id": "call-1", "name": "send_email", "args": {"to": "bob"}}}],
                }
            }
        ]
    }
    blocked = {"promptFeedback": {"blockReason": "SAFETY"}}
    mock.aio.models.generate_content = AsyncMock(
        return_value=types.GenerateContentResponse.model_validate({**call_hop, **blocked})
    )
    mock.aio.models.generate_content_stream = AsyncMock(
        return_value=_async_iter([types.GenerateContentResponse.model_validate(hop) for hop in (call_hop, blocked)])
    )

    with pytest.raises(ResponseInvalidatedException, match="SAFETY"):
        if stream:
            await client.get_response(
                [Message(role="user", contents=["email bob"])], stream=True, options={"tools": [send_email]}
            ).get_final_response()
        else:
            await client.get_response([Message(role="user", contents=["email bob"])], options={"tools": [send_email]})

    assert executions == []
