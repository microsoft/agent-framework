# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import warnings
from collections.abc import Iterator, Mapping
from functools import wraps
from importlib import import_module
from pathlib import Path
from typing import Annotated, Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import agent_framework._telemetry as telemetry
import pytest
from agent_framework import (
    Agent,
    AgentResponseUpdate,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    FunctionInvocationConfiguration,
    Message,
    SupportsChatGetResponse,
    tool,
)
from agent_framework._sessions import AgentSession
from agent_framework._telemetry import get_user_agent, mark_feature_used
from agent_framework.exceptions import ChatClientException, ChatClientInvalidRequestException
from agent_framework_openai import (
    OpenAIChatClient,
    OpenAIChatOptions,
    OpenAIContentFilterException,
    OpenAIContinuationToken,
)
from agent_framework_openai._chat_client import RawOpenAIChatClient
from azure.ai.projects.models import MCPTool as FoundryMCPTool
from azure.core.exceptions import ResourceNotFoundError
from azure.core.pipeline import Pipeline
from azure.core.pipeline.policies import RedirectPolicy, UserAgentPolicy
from azure.core.pipeline.transport import HttpRequest, HttpResponse, HttpTransport
from azure.identity import AzureCliCredential
from openai import AsyncOpenAI, BadRequestError, DefaultAsyncHttpxClient
from pydantic import BaseModel
from pytest import param

from agent_framework_foundry import FoundryChatClient, RawFoundryChatClient
from agent_framework_foundry._feature_usage import FeatureIndex, FeatureUsagePolicy
from agent_framework_foundry._tools import _to_plain_dict

_OPENAI_HTTPX = cast(Any, import_module(DefaultAsyncHttpxClient.__mro__[1].__module__.partition(".")[0]))


class OutputStruct(BaseModel):
    """A structured output for testing purposes."""

    location: str
    weather: str | None = None


class FoundryReasoningItem(BaseModel):
    """Minimal Foundry reasoning item used to verify provider-native replay."""

    type: str = "reasoning"
    id: str
    response_id: str
    summary: list[Any]
    content: list[Any]


@pytest.mark.parametrize(
    "url",
    [
        "https://project.services.ai.azure.com/api/projects/test",
        "https://project.openai.azure.com/openai/v1/embeddings",
    ],
)
def test_foundry_feature_usage_policy_refreshes_user_agent(url: str) -> None:
    with telemetry._feature_mask_lock:
        telemetry._feature_mask = 0
    mark_feature_used(FeatureIndex.FOUNDRY_CHAT_CLIENT)
    request = MagicMock()
    request.http_request.url = url
    request.http_request.headers = {"User-Agent": "azsdk-python-ai-projects/1.0 agent-framework-python/1.0"}
    FeatureUsagePolicy().on_request(request)

    assert request.http_request.headers["User-Agent"] == (
        "azsdk-python-ai-projects/1.0 agent-framework-python/1.0 (feat=v1.1000000000000)"
    )


def test_foundry_feature_usage_policy_removes_token_on_cross_origin_redirect() -> None:
    class _Response(HttpResponse):
        def body(self) -> bytes:
            return b""

    class _RedirectTransport(HttpTransport[HttpRequest, HttpResponse]):
        def __init__(self) -> None:
            self.sent_headers: list[dict[str, str]] = []

        def __enter__(self) -> _RedirectTransport:
            return self

        def __exit__(self, *args: Any) -> None:
            self.close()

        def open(self) -> None:
            pass

        def close(self) -> None:
            pass

        def send(self, request: HttpRequest, **kwargs: Any) -> HttpResponse:
            self.sent_headers.append(dict(request.headers))
            response = _Response(request, None)
            if len(self.sent_headers) == 1:
                response.status_code = 302
                response.headers = {"location": "https://example.com/redirected"}
            else:
                response.status_code = 200
                response.headers = {}
            return response

    with telemetry._feature_mask_lock:
        telemetry._feature_mask = 0
    mark_feature_used(FeatureIndex.FOUNDRY_CHAT_CLIENT)
    transport = _RedirectTransport()
    pipeline = cast(Any, Pipeline)(
        transport, [UserAgentPolicy(user_agent=get_user_agent()), RedirectPolicy(), FeatureUsagePolicy()]
    )

    pipeline.run(HttpRequest("GET", "https://project.services.ai.azure.com/api/projects/test"))

    assert "(feat=v1." in transport.sent_headers[0]["User-Agent"]
    assert "(feat=v1." not in transport.sent_headers[1]["User-Agent"]


def test_foundry_feature_index_owns_toolbox_bit() -> None:
    assert FeatureIndex.FOUNDRY_TOOLBOX == 53


def test_raw_foundry_chat_client_owns_foundry_feature_bit() -> None:
    assert RawFoundryChatClient._FEATURE_USAGE_INDEX is FeatureIndex.FOUNDRY_CHAT_CLIENT


@tool(approval_mode="never_require")
async def get_weather(location: Annotated[str, "The location as a city name"]) -> str:
    """Get the current weather in a given location."""
    return f"The current weather in {location} is sunny."


skip_if_foundry_integration_tests_disabled = pytest.mark.skipif(
    os.getenv("FOUNDRY_PROJECT_ENDPOINT", "") in ("", "https://test-project.services.ai.azure.com/")
    or os.getenv("FOUNDRY_MODEL", "") == "",
    reason="No real FOUNDRY_PROJECT_ENDPOINT or FOUNDRY_MODEL provided; skipping integration tests.",
)

_TEST_FOUNDRY_PROJECT_ENDPOINT = "https://test-project.services.ai.azure.com/"
_TEST_FOUNDRY_MODEL = "test-gpt-4o"
_FOUNDRY_CHAT_ENV_VARS = ("FOUNDRY_PROJECT_ENDPOINT", "FOUNDRY_MODEL")


@pytest.fixture(autouse=True)
def clear_foundry_chat_settings_env(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Prevent unit tests from inheriting Foundry chat settings from the shell."""

    if request.node.get_closest_marker("integration") is not None:
        return

    for env_var in _FOUNDRY_CHAT_ENV_VARS:
        monkeypatch.delenv(env_var, raising=False)


def _with_foundry_debug() -> Any:
    def decorator(func: Any) -> Any:
        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await func(*args, **kwargs)
            except Exception as exc:
                debug_message = (
                    "Foundry debug: "
                    f"project_endpoint={os.getenv('FOUNDRY_PROJECT_ENDPOINT', '<unset>')}, "
                    f"model={os.getenv('FOUNDRY_MODEL', '<unset>')}"
                )
                exc.add_note(debug_message)
                raise

        return wrapper

    return decorator


def _as_raw(mock_response: MagicMock) -> MagicMock:
    """Wrap ``mock_response`` so it looks like an OpenAI ``with_raw_response`` wrapper.

    The chat client calls ``responses.with_raw_response.create`` and then ``.parse()``
    on the returned wrapper to get the actual response payload, plus ``.headers`` to
    surface the ``x-ms-served-model`` Azure header.
    """
    mock_response.parse = MagicMock(return_value=mock_response)
    mock_response.headers = {}
    return mock_response


def _make_mock_openai_client() -> MagicMock:
    client = MagicMock()
    client.default_headers = {}
    client.responses = MagicMock()
    client.responses.create = AsyncMock()
    client.responses.with_raw_response = MagicMock()
    client.responses.with_raw_response.create = AsyncMock()
    client.responses.with_raw_response.retrieve = AsyncMock()
    client.files = MagicMock()
    client.files.create = AsyncMock()
    client.files.delete = AsyncMock()
    client.vector_stores = MagicMock()
    client.vector_stores.create = AsyncMock()
    client.vector_stores.delete = AsyncMock()
    client.vector_stores.files = MagicMock()
    client.vector_stores.files.create_and_poll = AsyncMock()
    return client


async def create_vector_store(client: FoundryChatClient) -> tuple[str, Content]:
    """Create a vector store with sample documents for testing."""
    file = await client.client.files.create(
        file=("todays_weather.txt", b"The weather today is sunny with a high of 75F."),
        purpose="user_data",
    )
    vector_store = await client.client.vector_stores.create(
        name="knowledge_base",
        expires_after={"anchor": "last_active_at", "days": 1},
    )
    result = await client.client.vector_stores.files.create_and_poll(
        vector_store_id=vector_store.id,
        file_id=file.id,
        poll_interval_ms=1000,
    )
    if result.last_error is not None:
        raise RuntimeError(f"Vector store file processing failed with status: {result.last_error.message}")

    return file.id, Content.from_hosted_vector_store(vector_store_id=vector_store.id)


async def delete_vector_store(client: FoundryChatClient, file_id: str, vector_store_id: str) -> None:
    """Delete the vector store after tests."""
    await client.client.vector_stores.delete(vector_store_id=vector_store_id)
    await client.client.files.delete(file_id=file_id)


def test_init() -> None:
    mock_openai_client = _make_mock_openai_client()
    mock_project_client = MagicMock()
    mock_project_client.get_openai_client.return_value = mock_openai_client

    client = FoundryChatClient(project_client=mock_project_client, model=_TEST_FOUNDRY_MODEL)

    assert client.model == _TEST_FOUNDRY_MODEL
    assert client.project_client is mock_project_client
    assert isinstance(client, SupportsChatGetResponse)
    mock_project_client.get_openai_client.assert_called_once_with()


def test_raw_foundry_chat_client_init_uses_explicit_parameters() -> None:
    signature = inspect.signature(RawFoundryChatClient.__init__)

    assert "default_headers" in signature.parameters
    assert "compaction_strategy" in signature.parameters
    assert "tokenizer" in signature.parameters
    assert "additional_properties" in signature.parameters
    assert all(parameter.kind != inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values())


def test_foundry_chat_client_init_uses_explicit_parameters() -> None:
    signature = inspect.signature(FoundryChatClient.__init__)

    assert "default_headers" in signature.parameters
    assert "compaction_strategy" in signature.parameters
    assert "tokenizer" in signature.parameters
    assert "additional_properties" in signature.parameters
    assert all(parameter.kind != inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values())


def test_init_applies_timeout_to_openai_client() -> None:
    mock_openai_client = _make_mock_openai_client()
    timeout_client = _make_mock_openai_client()
    mock_openai_client.with_options.return_value = timeout_client
    mock_project_client = MagicMock()
    mock_project_client.get_openai_client.return_value = mock_openai_client

    client = FoundryChatClient(project_client=mock_project_client, model=_TEST_FOUNDRY_MODEL, timeout=12.5)

    mock_openai_client.with_options.assert_called_once_with(timeout=12.5)
    assert client.client is timeout_client


def test_init_without_timeout_keeps_openai_client() -> None:
    mock_openai_client = _make_mock_openai_client()
    mock_project_client = MagicMock()
    mock_project_client.get_openai_client.return_value = mock_openai_client

    client = FoundryChatClient(project_client=mock_project_client, model=_TEST_FOUNDRY_MODEL)

    mock_openai_client.with_options.assert_not_called()
    assert client.client is mock_openai_client


async def test_init_with_default_header() -> None:
    default_headers = {"X-Unit-Test": "test-guid"}
    mock_openai_client = AsyncOpenAI(api_key="test-key")
    project_client = MagicMock(spec=["get_openai_client"])
    project_client.get_openai_client.return_value = mock_openai_client

    try:
        client = FoundryChatClient(
            project_client=project_client,
            model=_TEST_FOUNDRY_MODEL,
            default_headers=default_headers,
        )

        assert client.model == _TEST_FOUNDRY_MODEL
        assert client.to_dict()["default_headers"] == default_headers
        for key, value in default_headers.items():
            assert client.default_headers is not None
            assert key in client.default_headers
            assert client.default_headers[key] == value
        project_client.get_openai_client.assert_called_once_with(default_headers=default_headers)
    finally:
        await mock_openai_client.close()


def test_init_with_project_endpoint_creates_project_client() -> None:
    credential = MagicMock()
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client

    with patch("agent_framework_foundry._chat_client.AIProjectClient", return_value=project_client) as factory:
        client = FoundryChatClient(
            project_endpoint=_TEST_FOUNDRY_PROJECT_ENDPOINT,
            model=_TEST_FOUNDRY_MODEL,
            credential=credential,
            allow_preview=True,
        )

    assert client.project_client is project_client
    assert client.model == _TEST_FOUNDRY_MODEL
    assert factory.call_args.kwargs["endpoint"] == _TEST_FOUNDRY_PROJECT_ENDPOINT
    assert factory.call_args.kwargs["credential"] is credential
    assert factory.call_args.kwargs["allow_preview"] is True
    assert factory.call_args.kwargs["user_agent"] == get_user_agent()
    policies = factory.call_args.kwargs["per_retry_policies"]
    assert len(policies) == 1
    assert isinstance(policies[0], FeatureUsagePolicy)
    assert "custom_hook_policy" not in factory.call_args.kwargs
    project_client.get_openai_client.assert_called_once_with(http_client=ANY)


def test_init_with_empty_model_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FOUNDRY_MODEL", raising=False)
    mock_openai_client = _make_mock_openai_client()
    mock_project_client = MagicMock()
    mock_project_client.get_openai_client.return_value = mock_openai_client

    with pytest.raises(ValueError, match="Model is required"):
        FoundryChatClient(project_client=mock_project_client)


def test_init_with_empty_project_source_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FOUNDRY_PROJECT_ENDPOINT", raising=False)

    with pytest.raises(ValueError, match="Either 'project_endpoint' or 'project_client' is required"):
        FoundryChatClient(model=_TEST_FOUNDRY_MODEL)


def test_init_with_project_endpoint_requires_credential() -> None:
    with pytest.raises(ValueError, match="Azure credential is required"):
        FoundryChatClient(
            project_endpoint=_TEST_FOUNDRY_PROJECT_ENDPOINT,
            model=_TEST_FOUNDRY_MODEL,
        )


async def test_configure_azure_monitor() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    project_client.telemetry.get_application_insights_connection_string = AsyncMock(
        return_value="InstrumentationKey=test-key;IngestionEndpoint=https://test.endpoint"
    )
    client = FoundryChatClient(project_client=project_client, model=_TEST_FOUNDRY_MODEL)

    mock_configure = MagicMock()
    mock_views = MagicMock(return_value=[])
    mock_resource = MagicMock()
    mock_enable = MagicMock()

    with (
        patch.dict(
            "sys.modules",
            {"azure.monitor.opentelemetry": MagicMock(configure_azure_monitor=mock_configure)},
        ),
        patch("agent_framework.observability.create_metric_views", mock_views),
        patch("agent_framework.observability.create_resource", return_value=mock_resource),
        patch("agent_framework.observability.enable_instrumentation", mock_enable),
    ):
        await client.configure_azure_monitor(enable_sensitive_data=True)

    project_client.telemetry.get_application_insights_connection_string.assert_called_once()
    mock_configure.assert_called_once()
    call_kwargs = mock_configure.call_args.kwargs
    assert call_kwargs["connection_string"] == "InstrumentationKey=test-key;IngestionEndpoint=https://test.endpoint"
    assert call_kwargs["views"] == []
    assert call_kwargs["resource"] is mock_resource
    mock_enable.assert_called_once_with(enable_sensitive_data=True)


async def test_configure_azure_monitor_resource_not_found() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    project_client.telemetry.get_application_insights_connection_string = AsyncMock(
        side_effect=ResourceNotFoundError("No Application Insights found")
    )
    client = FoundryChatClient(project_client=project_client, model=_TEST_FOUNDRY_MODEL)

    await client.configure_azure_monitor()

    project_client.telemetry.get_application_insights_connection_string.assert_called_once()


async def test_configure_azure_monitor_import_error() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    project_client.telemetry.get_application_insights_connection_string = AsyncMock(
        return_value="InstrumentationKey=test-key"
    )
    client = FoundryChatClient(project_client=project_client, model=_TEST_FOUNDRY_MODEL)
    original_import = __import__

    def _import_with_missing_azure_monitor(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        if name == "azure.monitor.opentelemetry":
            raise ImportError("No module named 'azure.monitor.opentelemetry'")
        return original_import(name, globals, locals, fromlist, level)

    with (
        patch.dict(sys.modules, {"azure.monitor.opentelemetry": None}),
        patch("builtins.__import__", side_effect=_import_with_missing_azure_monitor),
        pytest.raises(ImportError, match="azure-monitor-opentelemetry is required"),
    ):
        await client.configure_azure_monitor()


async def test_configure_azure_monitor_with_custom_resource() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    project_client.telemetry.get_application_insights_connection_string = AsyncMock(
        return_value="InstrumentationKey=test-key"
    )
    client = FoundryChatClient(project_client=project_client, model=_TEST_FOUNDRY_MODEL)

    custom_resource = MagicMock()
    mock_configure = MagicMock()

    with (
        patch.dict(
            "sys.modules",
            {"azure.monitor.opentelemetry": MagicMock(configure_azure_monitor=mock_configure)},
        ),
        patch("agent_framework.observability.create_metric_views", return_value=[]),
        patch("agent_framework.observability.create_resource") as mock_create_resource,
        patch("agent_framework.observability.enable_instrumentation"),
    ):
        await client.configure_azure_monitor(resource=custom_resource)

    mock_create_resource.assert_not_called()
    call_kwargs = mock_configure.call_args.kwargs
    assert call_kwargs["resource"] is custom_resource


async def test_get_response_with_invalid_input() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")

    with pytest.raises(ChatClientInvalidRequestException, match="Messages are required"):
        await client.get_response(messages=[])


async def test_get_response_does_not_request_encrypted_reasoning_by_default() -> None:
    """Foundry chat calls must not opt into encrypted reasoning unless requested."""
    mock_response = MagicMock(
        id="response_123",
        model="test-model",
        created_at=1000000000,
        metadata={},
        output_parsed=None,
        output=[],
        usage=None,
        finish_reason=None,
        conversation=None,
        status="completed",
    )

    async def create_response(**kwargs: Any) -> Any:
        if "reasoning.encrypted_content" in kwargs.get("include", []):
            raise ValueError("Encrypted content is not supported with this model.")
        return _as_raw(mock_response)

    mock_openai_client = _make_mock_openai_client()
    mock_openai_client.responses.with_raw_response.create.side_effect = create_response
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")

    response = await client.get_response([Message(role="user", contents=["Hello"])])

    assert response.response_id == "response_123"


async def test_get_response_preserves_explicit_encrypted_reasoning_opt_in() -> None:
    """Capable Foundry deployments can receive an explicit encrypted-reasoning opt-in."""
    mock_response = MagicMock(
        id="response_123",
        model="test-model",
        created_at=1000000000,
        metadata={},
        output_parsed=None,
        output=[],
        usage=None,
        finish_reason=None,
        conversation=None,
        status="completed",
    )

    async def create_response(**kwargs: Any) -> Any:
        if "reasoning.encrypted_content" not in kwargs.get("include", []):
            raise ValueError("Encrypted reasoning opt-in was not forwarded.")
        return _as_raw(mock_response)

    mock_openai_client = _make_mock_openai_client()
    mock_openai_client.responses.with_raw_response.create.side_effect = create_response
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")

    response = await client.get_response(
        [Message(role="user", contents=["Hello"])],
        options={"include": ["reasoning.encrypted_content"]},
    )

    assert response.response_id == "response_123"


async def test_stateless_replay_uses_foundry_reasoning_item_without_encrypted_content() -> None:
    reasoning_item = FoundryReasoningItem(
        id="rs_foundry",
        response_id="resp_background",
        summary=[],
        content=[],
    )
    function_call = MagicMock(
        type="function_call",
        id="fc_foundry",
        call_id="call_foundry",
        arguments='{"step":1}',
        status="completed",
    )
    function_call.name = "lookup_probe"
    mock_response = MagicMock(
        id="resp_background",
        model="test-model",
        created_at=1000000000,
        metadata={},
        output_parsed=None,
        output=[reasoning_item, function_call],
        usage=None,
        conversation=None,
        status="completed",
        incomplete_details=None,
    )

    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")
    response = client._parse_response_from_openai(mock_response, options={"store": False})

    messages = [
        Message(role="user", contents=["Run the probe."]),
        *response.messages,
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="call_foundry", result="probe-result-step-1")],
        ),
    ]
    _, run_options, _ = await client._prepare_request(messages, {"store": False})

    assert run_options["input"] == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Run the probe."}],
        },
        {
            "type": "reasoning",
            "id": "rs_foundry",
            "response_id": "resp_background",
            "summary": [],
            "content": [],
        },
        {
            "call_id": "call_foundry",
            "id": "fc_foundry",
            "type": "function_call",
            "name": "lookup_probe",
            "arguments": '{"step":1}',
            "status": "completed",
        },
        {
            "call_id": "call_foundry",
            "type": "function_call_output",
            "output": "probe-result-step-1",
        },
    ]


def test_streaming_stateless_replay_prefers_completed_foundry_reasoning_item() -> None:
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    added = MagicMock()
    added.type = "response.output_item.added"
    added.output_index = 0
    added.item = FoundryReasoningItem(
        id="rs_foundry",
        response_id="resp_incomplete",
        summary=[],
        content=[],
    )
    done = MagicMock()
    done.type = "response.output_item.done"
    done.output_index = 0
    done.item = FoundryReasoningItem(
        id="rs_foundry",
        response_id="resp_complete",
        summary=[],
        content=[],
    )

    response = ChatResponse.from_updates([
        client._parse_chunk_from_openai(added, {}, {}),
        client._parse_chunk_from_openai(done, {}, {}),
    ])

    reasoning_items = client._prepare_reasoning_items_for_openai(response.messages)

    assert reasoning_items == {
        "rs_foundry": {
            "type": "reasoning",
            "id": "rs_foundry",
            "response_id": "resp_complete",
            "summary": [],
            "content": [],
        }
    }


async def test_stateless_replay_accepts_canonical_foundry_reasoning_metadata() -> None:
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")
    reasoning_item = {
        "type": "reasoning",
        "id": "rs_canonical",
        "response_id": "resp_canonical",
        "summary": [],
        "content": [],
    }
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_canonical",
                    text="",
                    additional_properties={"foundry": {"reasoning_item": reasoning_item}},
                ),
                Content.from_function_call(
                    call_id="call_canonical",
                    name="lookup_probe",
                    arguments='{"step":1}',
                ),
            ],
        ),
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="call_canonical", result="probe-result-step-1")],
        ),
    ]

    _, run_options, _ = await client._prepare_request(messages, {"store": False})

    assert run_options["input"][0] == reasoning_item


async def test_stateless_replay_rejects_incomplete_foundry_reasoning_item() -> None:
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(id="rs_incomplete", text=""),
                Content.from_function_call(
                    call_id="call_incomplete",
                    name="lookup_probe",
                    arguments='{"step":1}',
                ),
            ],
        ),
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="call_incomplete", result="probe-result-step-1")],
        ),
    ]

    with pytest.raises(
        ChatClientInvalidRequestException,
        match="rs_incomplete.*required reasoning replay data is missing or invalid",
    ):
        await client._prepare_request(messages, {"store": False})


async def test_stateless_replay_rejects_malformed_stored_foundry_reasoning_item() -> None:
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")
    messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_text_reasoning(
                    id="rs_malformed",
                    text="",
                    additional_properties={
                        "__foundry_reasoning_replay_item__": {
                            "id": "rs_malformed",
                        }
                    },
                ),
                Content.from_function_call(
                    call_id="call_malformed",
                    name="lookup_probe",
                    arguments='{"step":1}',
                ),
            ],
        ),
        Message(
            role="tool",
            contents=[Content.from_function_result(call_id="call_malformed", result="probe-result-step-1")],
        ),
    ]

    with pytest.raises(
        ChatClientInvalidRequestException,
        match="rs_malformed.*required reasoning replay data is missing or invalid",
    ):
        await client._prepare_request(messages, {"store": False})


async def test_web_search_tool_with_location() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")

    web_search_tool = FoundryChatClient.get_web_search_tool(
        user_location={
            "city": "Seattle",
            "country": "US",
            "region": "WA",
            "timezone": "America/Los_Angeles",
        }
    )

    assert web_search_tool.user_location is not None
    assert web_search_tool.user_location.city == "Seattle"
    assert web_search_tool.user_location.country == "US"
    _, run_options, _ = await client._prepare_request(
        messages=[Message(role="user", contents=["What's the weather?"])],
        options={"tools": [web_search_tool], "tool_choice": "auto"},
    )

    assert run_options["tools"] == [web_search_tool]
    assert run_options["tool_choice"] == "auto"


async def test_code_interpreter_tool_variations() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")

    code_tool = FoundryChatClient.get_code_interpreter_tool()
    assert cast(dict[str, Any], code_tool.container)["type"] == "auto"

    _, run_options, _ = await client._prepare_request(
        messages=[Message("user", ["Run some code"])],
        options={"tools": [code_tool]},
    )

    assert run_options["tools"] == [code_tool]

    code_tool_with_files = FoundryChatClient.get_code_interpreter_tool(file_ids=["file1", "file2"])
    assert cast(Any, code_tool_with_files.container).file_ids == ["file1", "file2"]

    _, run_options, _ = await client._prepare_request(
        messages=[Message(role="user", contents=["Process these files"])],
        options={"tools": [code_tool_with_files]},
    )

    assert run_options["tools"] == [code_tool_with_files]


async def test_hosted_file_search_tool_validation() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")

    with pytest.raises(ValueError, match="vector_store_ids"):
        FoundryChatClient.get_file_search_tool(vector_store_ids=[])

    file_search_tool = FoundryChatClient.get_file_search_tool(vector_store_ids=["vs_123"])
    assert file_search_tool.vector_store_ids == ["vs_123"]

    _, run_options, _ = await client._prepare_request(
        messages=[Message("user", ["Test"])],
        options={"tools": [file_search_tool]},
    )

    assert run_options["tools"] == [file_search_tool]


async def test_chat_message_parsing_with_function_calls() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")

    function_call = Content.from_function_call(
        call_id="test-call-id",
        name="test_function",
        arguments='{"param": "value"}',
        additional_properties={"fc_id": "test-fc-id"},
    )
    function_result = Content.from_function_result(call_id="test-call-id", result="Function executed successfully")
    messages = [
        Message(role="user", contents=["Call a function"]),
        Message(role="assistant", contents=[function_call]),
        Message(role="tool", contents=[function_result]),
    ]

    prepared_messages = client._prepare_messages_for_openai(messages, request_uses_service_side_storage=False)

    assert prepared_messages == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Call a function"}],
        },
        {
            "call_id": "test-call-id",
            "id": "fc_test-fc-id",
            "type": "function_call",
            "name": "test_function",
            "arguments": '{"param": "value"}',
        },
        {
            "call_id": "test-call-id",
            "type": "function_call_output",
            "output": "Function executed successfully",
        },
    ]


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        pytest.param([], "", id="empty-list"),
        pytest.param([{"value": 1}], '[{"value": 1}]', id="non-empty-list"),
    ],
)
def test_foundry_function_result_list_respects_rich_output_capability(
    output: list[dict[str, Any]],
    expected: str,
) -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")
    content = Content("function_result", call_id="test-call-id", result=output)

    result = client._prepare_content_for_openai("user", content)

    assert result["output"] == expected


async def test_content_filter_exception() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")

    mock_error = BadRequestError(
        message="Content filter error",
        response=MagicMock(),
        body={"error": {"code": "content_filter", "message": "Content filter error"}},
    )
    mock_error.code = "content_filter"
    cast(Any, client.client.responses.with_raw_response.create).side_effect = mock_error

    with pytest.raises(OpenAIContentFilterException) as exc_info:
        await client.get_response(messages=[Message(role="user", contents=["Test message"])])

    assert "content error" in str(exc_info.value)


def test_filtered_function_invocation_response_skips_structured_parse() -> None:
    """Foundry's outer function-invocation finalizer must preserve filtered output."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    response = client._finalize_function_invocation_updates(
        [
            ChatResponseUpdate(
                contents=[Content.from_text('{"location":"Seattle","weather":"par')],
                finish_reason="content_filter",
            )
        ],
        response_format=OutputStruct,
    )

    assert response.finish_reason == "content_filter"
    actual_error: Exception | None = None
    try:
        value = response.value
    except Exception as ex:
        actual_error = ex
        value = None
    assert actual_error is None, f"expected filtered value to remain None; actual parse error: {actual_error!r}"
    assert value is None


def test_function_invocation_response_retains_sdk_parsed_value() -> None:
    """Keep the SDK-selected model instead of parsing concatenated output text."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")
    expected = OutputStruct(location="Seattle", weather="Sunny")
    parsed_response = MagicMock(output_parsed=expected)

    with patch.object(client, "_parse_terminal_response_from_updates", return_value=parsed_response):
        response = client._finalize_function_invocation_updates(
            [
                ChatResponseUpdate(
                    contents=[Content.from_text(expected.model_dump_json())],
                    message_id="same-message",
                ),
                ChatResponseUpdate(
                    contents=[Content.from_text(OutputStruct(location="Paris").model_dump_json())],
                    message_id="same-message",
                    finish_reason="stop",
                ),
            ],
            response_format=OutputStruct,
        )

    actual_error: Exception | None = None
    try:
        actual_value = response.value
    except Exception as ex:
        actual_error = ex
        actual_value = None
    assert actual_value == expected, f"expected SDK-parsed value {expected!r}; got {actual_value!r} ({actual_error!r})"


def test_foundry_chat_agent_run_retains_sdk_parsed_value() -> None:
    """Agent.run keeps the SDK-selected model across streamed update aggregation."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")
    expected = OutputStruct(location="Seattle", weather="Sunny")
    parsed_response = MagicMock(output_parsed=expected)
    updates = [
        AgentResponseUpdate(
            contents=[Content.from_text(expected.model_dump_json())],
            raw_representation=ChatResponseUpdate(
                contents=[Content.from_text(expected.model_dump_json())],
                message_id="same-message",
            ),
        ),
        AgentResponseUpdate(
            contents=[Content.from_text(OutputStruct(location="Paris").model_dump_json())],
            raw_representation=ChatResponseUpdate(
                contents=[Content.from_text(OutputStruct(location="Paris").model_dump_json())],
                message_id="same-message",
                finish_reason="stop",
            ),
        ),
    ]

    with patch.object(client, "_parse_terminal_response_from_updates", return_value=parsed_response):
        response = client._finalize_agent_response_updates(updates, response_format=OutputStruct)

    actual_error: Exception | None = None
    try:
        actual_value = response.value
    except Exception as ex:
        actual_error = ex
        actual_value = None
    assert actual_value == expected, (
        f"expected Agent.run SDK-parsed value {expected!r}; got {actual_value!r} ({actual_error!r})"
    )


def test_function_invocation_uses_final_non_null_finish_reason() -> None:
    """A later successful model turn retains structured parsing after a filtered tool turn."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")
    response = client._finalize_function_invocation_updates(
        [
            ChatResponseUpdate(
                contents=[Content.from_text('{"location":"Seattle')],
                message_id="filtered-turn",
                finish_reason="content_filter",
            ),
            ChatResponseUpdate(
                contents=[Content.from_text('{"location":"Seattle","weather":"Sunny"}')],
                message_id="final-turn",
                finish_reason="stop",
            ),
        ],
        response_format=OutputStruct,
    )

    assert response.finish_reason == "stop"
    assert response.value == OutputStruct(location="Seattle", weather="Sunny")


async def test_response_format_parse_path() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")

    mock_parsed_response = MagicMock()
    mock_parsed_response.id = "parsed_response_123"
    mock_parsed_response.text = "Parsed response"
    mock_parsed_response.model = "test-model"
    mock_parsed_response.created_at = 1000000000
    mock_parsed_response.metadata = {}
    mock_parsed_response.output_parsed = OutputStruct(location="Parsed")
    mock_parsed_response.usage = None
    mock_parsed_response.finish_reason = None
    mock_parsed_response.conversation = None
    client.client.responses.with_raw_response.create = AsyncMock(return_value=_as_raw(mock_parsed_response))

    response = await client.get_response(
        messages=[Message(role="user", contents=["Test message"])],
        options={"response_format": OutputStruct, "store": True},
    )
    assert response.response_id == "parsed_response_123"
    assert response.conversation_id == "parsed_response_123"
    assert response.model == "test-model"


async def test_response_format_parse_path_with_conversation_id() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")

    mock_parsed_response = MagicMock()
    mock_parsed_response.id = "parsed_response_123"
    mock_parsed_response.text = "Parsed response"
    mock_parsed_response.model = "test-model"
    mock_parsed_response.created_at = 1000000000
    mock_parsed_response.metadata = {}
    mock_parsed_response.output_parsed = OutputStruct(location="Parsed")
    mock_parsed_response.usage = None
    mock_parsed_response.finish_reason = None
    mock_parsed_response.conversation = MagicMock()
    mock_parsed_response.conversation.id = "conversation_456"
    client.client.responses.with_raw_response.create = AsyncMock(return_value=_as_raw(mock_parsed_response))

    response = await client.get_response(
        messages=[Message(role="user", contents=["Test message"])],
        options={"response_format": OutputStruct, "store": True},
    )
    assert response.response_id == "parsed_response_123"
    assert response.conversation_id == "conversation_456"
    assert response.model == "test-model"


async def test_response_format_dict_parse_path() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")
    response_format = {"type": "object", "properties": {"answer": {"type": "string"}}}

    mock_response = MagicMock()
    mock_response.id = "response_123"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.metadata = {}
    mock_response.output_parsed = None
    mock_response.output = []
    mock_response.usage = None
    mock_response.finish_reason = None
    mock_response.conversation = None
    mock_response.status = "completed"

    mock_message_content = MagicMock()
    mock_message_content.type = "output_text"
    mock_message_content.text = '{"answer": "Parsed"}'
    mock_message_content.annotations = []
    mock_message_content.logprobs = None

    mock_message_item = MagicMock()
    mock_message_item.type = "message"
    mock_message_item.content = [mock_message_content]
    mock_response.output = [mock_message_item]
    client.client.responses.with_raw_response.create = AsyncMock(return_value=_as_raw(mock_response))

    response = await client.get_response(
        messages=[Message(role="user", contents=["Test message"])],
        options={"response_format": response_format},
    )

    assert response.response_id == "response_123"
    assert response.value is not None
    assert isinstance(response.value, dict)
    assert response.value["answer"] == "Parsed"


async def test_bad_request_error_non_content_filter() -> None:
    mock_openai_client = _make_mock_openai_client()
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")

    mock_error = BadRequestError(
        message="Invalid request",
        response=MagicMock(),
        body={"error": {"code": "invalid_request", "message": "Invalid request"}},
    )
    mock_error.code = "invalid_request"
    client.client.responses.with_raw_response.create = AsyncMock(side_effect=mock_error)

    with pytest.raises(ChatClientException) as exc_info:
        await client.get_response(
            messages=[Message(role="user", contents=["Test message"])],
            options={"response_format": OutputStruct},
        )

    assert "failed to complete the prompt" in str(exc_info.value)


def test_get_mcp_tool_merges_both_approval_lists() -> None:
    """Both approval lists must survive: overwriting the first with the second would
    silently auto-approve tools the caller asked to gate."""
    tool_config = FoundryChatClient.get_mcp_tool(
        name="MCP",
        url="https://mcp.example",
        approval_mode={
            "always_require_approval": ["dangerous_tool"],
            "never_require_approval": ["safe_tool"],
        },
    )
    assert tool_config["require_approval"] == {
        "always": {"tool_names": ["dangerous_tool"]},
        "never": {"tool_names": ["safe_tool"]},
    }


def test_get_mcp_tool_with_project_connection_id() -> None:
    tool_config = FoundryChatClient.get_mcp_tool(
        name="Docs MCP",
        project_connection_id="conn-123",
        allowed_tools=["search_docs"],
    )

    assert tool_config["project_connection_id"] == "conn-123"
    assert tool_config["allowed_tools"] == ["search_docs"]
    assert tool_config["server_label"] == "Docs_MCP"
    # ``server_url`` should not be fabricated when only a project connection is supplied.
    assert "server_url" not in tool_config


@pytest.mark.parametrize("allowed_tools", [None, [], ["read_only"]], ids=["omitted", "empty", "nonempty"])
@pytest.mark.parametrize(
    ("url", "project_connection_id"),
    [
        param("https://mcp.example", None, id="url"),
        param(None, "conn-123", id="connection"),
        param("https://mcp.example", "conn-123", id="url-and-connection"),
    ],
)
async def test_get_mcp_tool_preserves_allowed_tools_in_request(
    allowed_tools: list[str] | None, url: str | None, project_connection_id: str | None
) -> None:
    tool_config = FoundryChatClient.get_mcp_tool(
        name="Docs MCP",
        url=url,
        project_connection_id=project_connection_id,
        allowed_tools=allowed_tools,
        headers={"Authorization": "Bearer test-token"},
        approval_mode="never_require",
    )
    expected: dict[str, Any] = {
        "type": "mcp",
        "server_label": "Docs_MCP",
        "require_approval": "never",
    }
    if url is not None:
        expected["server_url"] = url
    if project_connection_id is not None:
        expected["project_connection_id"] = project_connection_id
    else:
        expected["headers"] = {"Authorization": "Bearer test-token"}
    if allowed_tools is not None:
        expected["allowed_tools"] = allowed_tools
    assert dict(tool_config) == expected

    requests: list[dict[str, Any]] = []

    def handle_request(request: Any) -> Any:
        requests.append(json.loads(request.content))
        return _OPENAI_HTTPX.Response(
            200,
            json={
                "id": "resp_test",
                "object": "response",
                "created_at": 0,
                "model": "test-model",
                "status": "completed",
                "output": [],
            },
        )

    async with AsyncOpenAI(
        api_key="test-key",
        base_url="https://example.test/v1",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handle_request)),
    ) as async_client:
        project_client = MagicMock()
        project_client.get_openai_client.return_value = async_client
        client = FoundryChatClient(project_client=project_client, model="test-model")
        await client.get_response([Message(role="user", contents=["Hello"])], options={"tools": [tool_config]})

    assert len(requests) == 1
    assert requests[0]["tools"] == [expected]


def test_get_mcp_tool_requires_url_or_project_connection_id() -> None:
    """Missing both ``url`` and ``project_connection_id`` is always invalid."""
    with pytest.raises(ValueError, match="url.*project_connection_id"):
        FoundryChatClient.get_mcp_tool(name="x")


def test_prepare_tools_for_openai_strips_extraneous_name_from_foundry_mcp_tool() -> None:
    """Toolbox-returned MCP tools may carry ``name``; Foundry Responses rejects it."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    tool = FoundryMCPTool(
        server_label="githubmcp",
        server_url="https://api.githubcopilot.com/mcp",
    )
    tool["project_connection_id"] = "githubmcp"
    tool["name"] = "githubmcp"

    response_tools = client._prepare_tools_for_openai([tool])

    assert len(response_tools) == 1
    prepared = response_tools[0]
    assert prepared["type"] == "mcp"
    assert prepared["server_label"] == "githubmcp"
    assert prepared["project_connection_id"] == "githubmcp"
    assert "name" not in prepared


def test_prepare_tools_for_openai_strips_read_model_fields_from_hosted_code_interpreter() -> None:
    """Hosted code interpreter tools may carry read-model-only name/description."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    tool = {
        "type": "code_interpreter",
        "name": "code_interpreter_t6bbtm",
        "description": "Hosted tool read model description",
        "container": {"file_ids": [], "type": "auto"},
    }

    response_tools = client._prepare_tools_for_openai([tool])

    assert len(response_tools) == 1
    prepared = response_tools[0]
    assert prepared["type"] == "code_interpreter"
    assert prepared["container"] == {"file_ids": [], "type": "auto"}
    assert "name" not in prepared
    assert "description" not in prepared


def test_prepare_tools_for_openai_injects_default_container_for_code_interpreter_dict() -> None:
    """Hosted code_interpreter without a container must get a default injected.

    The Azure SDK treats ``container`` as optional, but the Responses API rejects
    ``code_interpreter`` entries without one. The sanitizer backfills ``{"type": "auto"}``.
    """
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    tool = {
        "type": "code_interpreter",
        "name": "code_interpreter_t6bbtm",
    }

    response_tools = client._prepare_tools_for_openai([tool])

    assert len(response_tools) == 1
    prepared = response_tools[0]
    assert prepared["type"] == "code_interpreter"
    assert prepared["container"] == {"type": "auto"}
    assert "name" not in prepared


def test_prepare_tools_for_openai_injects_default_container_for_code_interpreter_sdk_instance() -> None:
    """SDK ``CodeInterpreterTool`` instances without a container must also be backfilled.

    Reproduces the hosted tool creation path that calls
    ``CodeInterpreterTool(name="code_interpreter")`` without a container.
    """
    from azure.ai.projects.models import CodeInterpreterTool

    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    response_tools = client._prepare_tools_for_openai([CodeInterpreterTool(name="code_interpreter")])

    assert len(response_tools) == 1
    prepared = response_tools[0]
    assert prepared["type"] == "code_interpreter"
    assert prepared["container"] == {"type": "auto"}
    assert "name" not in prepared


def test_prepare_tools_for_openai_preserves_existing_code_interpreter_container() -> None:
    """An already-populated container must not be overwritten by the sanitizer."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    explicit_container = {"file_ids": ["file_123"], "type": "auto"}
    tool = {"type": "code_interpreter", "container": explicit_container}

    response_tools = client._prepare_tools_for_openai([tool])

    assert response_tools[0]["container"] == explicit_container


def test_prepare_tools_for_openai_rejects_file_search_without_vector_store_ids() -> None:
    """``file_search`` without ``vector_store_ids`` is always invalid — surface a clear error."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    with pytest.raises(ValueError, match="vector_store_ids"):
        client._prepare_tools_for_openai([{"type": "file_search", "name": "fs"}])


def test_prepare_tools_for_openai_rejects_mcp_without_server_destination() -> None:
    """``mcp`` with neither ``server_url`` nor ``project_connection_id`` is always invalid."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    tool = FoundryMCPTool(server_label="orphan")

    with pytest.raises(ValueError, match="server_url.*project_connection_id"):
        client._prepare_tools_for_openai([tool])


def test_prepare_tools_for_openai_accepts_mcp_with_only_project_connection_id() -> None:
    """MCP tools backed by a Foundry connection (no ``server_url``) must still pass validation."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    tool = FoundryMCPTool(server_label="githubmcp")
    tool["project_connection_id"] = "githubmcp"

    response_tools = client._prepare_tools_for_openai([tool])

    assert len(response_tools) == 1
    assert response_tools[0]["project_connection_id"] == "githubmcp"
    assert "server_url" not in response_tools[0]


def test_prepare_tools_for_openai_strips_name_from_non_function_hosted_tool_dicts() -> None:
    """All non-function hosted tool payloads should drop top-level read-model names."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    response_tools = client._prepare_tools_for_openai([
        {
            "type": "file_search",
            "name": "file_search_tool_123",
            "description": "hosted tool decoration",
            "vector_store_ids": ["vs_123"],
        },
        {
            "type": "web_search",
            "name": "web_search_tool_456",
            "description": "hosted tool decoration",
        },
    ])

    assert len(response_tools) == 2
    assert response_tools[0]["type"] == "file_search"
    assert response_tools[0]["vector_store_ids"] == ["vs_123"]
    assert "name" not in response_tools[0]
    assert "description" not in response_tools[0]
    assert response_tools[1]["type"] == "web_search"
    assert "name" not in response_tools[1]
    assert "description" not in response_tools[1]


def test_prepare_tools_for_openai_serializes_bing_custom_search_tool() -> None:
    """Hosted Bing custom search tool contains nested models that must be JSON serializable."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    tool = FoundryChatClient.get_bing_custom_search_tool(
        connection_id="/subscriptions/x/connections/bing",
        instance_name="inst",
        market="zh-TW",
    )

    response_tools = client._prepare_tools_for_openai([tool])

    assert len(response_tools) == 1
    # Ensure nested Azure SDK models were converted and are JSON serializable
    dumped = json.dumps(response_tools)
    assert "bing_custom_search_preview" in dumped
    assert "project_connection_id" in dumped
    assert "inst" in dumped


def test_prepare_tools_for_openai_serializes_code_interpreter_with_auto_param() -> None:
    """Hosted code interpreter tool from factory must be JSON serializable."""
    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    tool = FoundryChatClient.get_code_interpreter_tool()
    response_tools = client._prepare_tools_for_openai([tool])

    assert len(response_tools) == 1
    dumped = json.dumps(response_tools)
    assert "code_interpreter" in dumped
    assert "auto" in dumped


def test_to_plain_dict_prefers_mapping_over_incompatible_as_dict() -> None:
    """Mapping objects with an incompatible as_dict method are converted without calling as_dict."""

    class IncompatibleMapping(Mapping[str, Any]):
        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data
            self.as_dict_called = False

        def __getitem__(self, key: str) -> Any:
            return self._data[key]

        def __iter__(self) -> Iterator[str]:
            return iter(self._data)

        def __len__(self) -> int:
            return len(self._data)

        def as_dict(self, required_arg: Any) -> dict[str, Any]:
            self.as_dict_called = True
            raise TypeError("as_dict() missing 1 required positional argument: 'required_arg'")

    class MockAzureSdkModel:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload
            self.as_dict_called = False

        def as_dict(self) -> dict[str, Any]:
            self.as_dict_called = True
            return self._payload

    nested_mapping = IncompatibleMapping({"inner_key": "inner_value"})
    sdk_model = MockAzureSdkModel({"sdk_key": "sdk_value"})
    nested_list_item = IncompatibleMapping({"list_key": 42})

    top_level = IncompatibleMapping({
        "type": "custom_hosted_tool",
        "nested": nested_mapping,
        "sdk": sdk_model,
        "items": [nested_list_item],
    })

    result = _to_plain_dict(top_level)

    # Verify that the result and nested containers are regular plain dictionaries
    assert type(result) is dict
    assert type(result["nested"]) is dict
    assert type(result["sdk"]) is dict
    assert type(result["items"][0]) is dict

    # Verify values are recursively converted
    assert result == {
        "type": "custom_hosted_tool",
        "nested": {"inner_key": "inner_value"},
        "sdk": {"sdk_key": "sdk_value"},
        "items": [{"list_key": 42}],
    }

    # Verify that as_dict was never invoked on mapping instances
    assert not top_level.as_dict_called
    assert not nested_mapping.as_dict_called
    assert not nested_list_item.as_dict_called

    # Verify that non-mapping Azure SDK model as_dict was invoked
    assert sdk_model.as_dict_called


def test_prepare_tools_for_openai_handles_mapping_with_incompatible_as_dict() -> None:
    """Hosted tool mapping with an incompatible as_dict method is sanitized and JSON serializable."""

    class IncompatibleToolMapping(Mapping[str, Any]):
        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data
            self.as_dict_called = False

        def __getitem__(self, key: str) -> Any:
            return self._data[key]

        def __iter__(self) -> Iterator[str]:
            return iter(self._data)

        def __len__(self) -> int:
            return len(self._data)

        def as_dict(self, required_arg: Any) -> dict[str, Any]:
            self.as_dict_called = True
            raise TypeError("as_dict() missing 1 required positional argument: 'required_arg'")

    project_client = MagicMock()
    project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=project_client, model="test-model")

    tool = IncompatibleToolMapping({
        "type": "code_interpreter",
        "container": {"type": "auto"},
        "name": "read_model_name",
        "description": "read_model_desc",
    })

    response_tools = client._prepare_tools_for_openai([tool])

    assert len(response_tools) == 1
    sanitized = response_tools[0]
    assert type(sanitized) is dict
    assert "name" not in sanitized
    assert "description" not in sanitized
    assert sanitized["type"] == "code_interpreter"
    assert sanitized["container"] == {"type": "auto"}
    assert not tool.as_dict_called

    dumped = json.dumps(response_tools)
    assert "code_interpreter" in dumped
    assert "auto" in dumped


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_foundry_integration_tests_disabled
@pytest.mark.parametrize(
    "option_name,option_value,needs_validation",
    [
        param("max_tokens", 500, False, id="max_tokens"),
        param("seed", 123, False, id="seed"),
        param("user", "test-user-id", False, id="user"),
        param("metadata", {"test_key": "test_value"}, False, id="metadata"),
        param("tool_choice", "none", True, id="tool_choice_none"),
        param("tools", [get_weather], True, id="tools_function"),
        param("tool_choice", "auto", True, id="tool_choice_auto"),
        param("response_format", OutputStruct, True, id="response_format_pydantic"),
        param(
            "response_format",
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "WeatherDigest",
                    "strict": True,
                    "schema": {
                        "title": "WeatherDigest",
                        "type": "object",
                        "properties": {
                            "location": {"type": "string"},
                            "conditions": {"type": "string"},
                        },
                        "required": ["location", "conditions"],
                        "additionalProperties": False,
                    },
                },
            },
            True,
            id="response_format_runtime_json_schema",
        ),
    ],
)
@_with_foundry_debug()
async def test_integration_options(
    option_name: str,
    option_value: Any,
    needs_validation: bool,
) -> None:
    client = FoundryChatClient(credential=cast(Any, AzureCliCredential()))
    client.function_invocation_configuration["max_iterations"] = 2

    if option_name.startswith("tools") or option_name.startswith("tool_choice"):
        messages = [Message(role="user", contents=["What is the weather in Seattle?"])]
    elif option_name.startswith("response_format"):
        messages = [Message(role="user", contents=["The weather in Seattle is sunny"])]
        messages.append(Message(role="user", contents=["What is the weather in Seattle?"]))
    else:
        messages = [Message(role="user", contents=["Say 'Hello World' briefly."])]

    options: dict[str, Any] = {option_name: option_value}
    if option_name.startswith("tool_choice"):
        options["tools"] = [get_weather]

    response = await client.get_response(
        messages=messages, options=cast(Any, options), stream=True
    ).get_final_response()

    assert isinstance(response, ChatResponse)
    assert response.text is not None
    assert len(response.text) > 0

    if needs_validation:
        if option_name.startswith("tools") or option_name.startswith("tool_choice"):
            text = response.text.lower()
            assert "sunny" in text or "seattle" in text
        elif option_name.startswith("response_format"):
            if option_value == OutputStruct:
                assert response.value is not None
                assert isinstance(response.value, OutputStruct)
                assert "seattle" in response.value.location.lower()
            else:
                assert response.value is not None
                assert isinstance(response.value, dict)
                assert "location" in response.value


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_foundry_integration_tests_disabled
@pytest.mark.parametrize("store", [True, False])
@_with_foundry_debug()
async def test_integration_background_local_tool_loop(store: bool) -> None:
    executions: list[int] = []

    @tool(approval_mode="never_require")
    def lookup_probe(step: int) -> str:
        """Return a deterministic marker for the requested step."""
        executions.append(step)
        return f"probe-result-step-{step}"

    client = FoundryChatClient(credential=cast(Any, AzureCliCredential()))
    client.function_invocation_configuration["max_iterations"] = 4
    agent = Agent(
        client=client,
        name=f"background_tool_probe_store_{str(store).lower()}",
        instructions=(
            "Call lookup_probe with step=1 exactly once. "
            "After receiving the tool result, return that exact result and do not call any tool again."
        ),
        tools=[lookup_probe],
        default_options=OpenAIChatOptions(
            store=store,
            allow_multiple_tool_calls=False,
            tool_choice={"mode": "required", "required_function_name": "lookup_probe"},
        ),
    )
    session = AgentSession()

    response = await agent.run(
        "Run the probe.",
        session=session,
        options=OpenAIChatOptions(background=True),
    )
    deadline = asyncio.get_running_loop().time() + 180
    while response.continuation_token is not None:
        if asyncio.get_running_loop().time() >= deadline:
            pytest.fail("Background local-tool probe did not finish within 180 seconds.")
        await asyncio.sleep(1)
        response = await agent.run(
            session=session,
            options=OpenAIChatOptions(
                continuation_token=cast(OpenAIContinuationToken, response.continuation_token),
            ),
        )

    assert executions == [1]
    assert response.text == "probe-result-step-1"


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_foundry_integration_tests_disabled
@_with_foundry_debug()
async def test_integration_web_search() -> None:
    client = FoundryChatClient(credential=cast(Any, AzureCliCredential()))

    web_search_tool = FoundryChatClient.get_web_search_tool()
    messages = [
        Message(
            role="user",
            contents=["Where is Microsoft's headquarters? Do a web search to find the answer."],
        )
    ]
    options: dict[str, Any] = {"tool_choice": "auto", "tools": [web_search_tool]}
    response = await client.get_response(
        messages=messages, options=cast(Any, options), stream=True
    ).get_final_response()

    assert isinstance(response, ChatResponse)
    assert "redmond" in response.text.lower()


@pytest.mark.flaky
@pytest.mark.integration
@pytest.mark.xfail(reason="Microsoft Foundry stopped accepting array-format output in function_call_output ~2026-04-03")
@skip_if_foundry_integration_tests_disabled
@_with_foundry_debug()
async def test_integration_tool_rich_content_image() -> None:
    image_path = Path(__file__).parent.parent / "assets" / "sample_image.jpg"
    image_bytes = image_path.read_bytes()

    @tool(approval_mode="never_require")
    def get_test_image() -> Content:
        return Content.from_data(data=image_bytes, media_type="image/jpeg")

    client = FoundryChatClient(credential=cast(Any, AzureCliCredential()))
    client.function_invocation_configuration["max_iterations"] = 2

    messages = [Message(role="user", contents=["Call the get_test_image tool and describe what you see."])]
    options: dict[str, Any] = {"tools": [get_test_image], "tool_choice": "auto"}

    response = await client.get_response(
        messages=messages, options=cast(Any, options), stream=True
    ).get_final_response()

    assert isinstance(response, ChatResponse)
    assert response.text is not None
    assert len(response.text) > 0
    assert "house" in response.text.lower(), f"Model did not describe the house image. Response: {response.text}"


def test_get_code_interpreter_tool() -> None:
    """Test code interpreter tool creation."""

    tool_obj = RawFoundryChatClient.get_code_interpreter_tool()
    assert tool_obj is not None


def test_get_code_interpreter_tool_with_file_ids() -> None:
    """Test code interpreter tool with file IDs."""

    tool_obj = RawFoundryChatClient.get_code_interpreter_tool(file_ids=["file-abc123"])
    assert tool_obj is not None


def test_code_interpreter_tool_serializes_to_otel_tool_definitions() -> None:
    """Hosted code interpreter tools must serialize into OTel tool definitions.

    Regression test: ``CodeInterpreterTool`` is an Azure SDK model (a non-dict ``Mapping``)
    whose nested ``container`` (``AutoCodeInterpreterToolParam``) is itself a non-dict
    ``Mapping``. Capturing telemetry for a request carrying this tool previously raised
    ``TypeError: Object of type AutoCodeInterpreterToolParam is not JSON serializable``.
    """
    import json

    from agent_framework.observability import OtelAttr, _get_span_attributes

    tool_obj = RawFoundryChatClient.get_code_interpreter_tool(file_ids=["assistant-abc123"])

    attributes = _get_span_attributes(operation_name="chat", provider_name="foundry", tools=tool_obj)

    definitions = json.loads(attributes[OtelAttr.TOOL_DEFINITIONS])
    assert definitions == [
        {
            "type": "code_interpreter",
            "name": "code_interpreter",
        }
    ]


def test_get_file_search_tool() -> None:
    """Test file search tool creation."""

    tool_obj = RawFoundryChatClient.get_file_search_tool(vector_store_ids=["vs_abc123"])
    assert tool_obj is not None


def test_get_file_search_tool_requires_vector_store_ids() -> None:
    """Test that empty vector_store_ids raises ValueError."""

    with pytest.raises(ValueError, match="vector_store_ids"):
        RawFoundryChatClient.get_file_search_tool(vector_store_ids=[])


def test_get_web_search_tool() -> None:
    """Test web search tool creation."""

    tool_obj = RawFoundryChatClient.get_web_search_tool()
    assert tool_obj is not None


def test_get_web_search_tool_with_location() -> None:
    """Test web search tool with user location."""

    tool_obj = RawFoundryChatClient.get_web_search_tool(
        user_location={"city": "Seattle", "country": "US"},
        search_context_size="high",
    )
    assert tool_obj is not None


def test_get_web_search_tool_allowed_domains() -> None:
    """allowed_domains is wrapped into the SDK filters field."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        tool_obj = RawFoundryChatClient.get_web_search_tool(allowed_domains=["example.com"])
    assert tool_obj.filters is not None
    assert tool_obj.filters.allowed_domains == ["example.com"]


def test_get_web_search_tool_custom_search_configuration() -> None:
    """custom_search_configuration is forwarded to the SDK without warning."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        tool_obj = RawFoundryChatClient.get_web_search_tool(
            custom_search_configuration={"connection_id": "c", "instance_name": "i"},
        )
    assert tool_obj.custom_search_configuration == {"connection_id": "c", "instance_name": "i"}


def test_get_image_generation_tool() -> None:
    """Test image generation tool creation."""

    tool_obj = RawFoundryChatClient.get_image_generation_tool()
    assert tool_obj is not None


def test_get_mcp_tool() -> None:
    """Test MCP tool creation."""

    tool_obj = RawFoundryChatClient.get_mcp_tool(
        name="my_mcp",
        url="https://mcp.example.com",
    )
    assert tool_obj is not None


def test_get_mcp_tool_with_connection_id() -> None:
    """Test MCP tool with project connection ID."""

    tool_obj = RawFoundryChatClient.get_mcp_tool(
        name="github_mcp",
        project_connection_id="conn_abc123",
        description="GitHub MCP via Foundry",
    )
    assert tool_obj is not None


def _skip_if_sdk_class_missing(name: str) -> Any:
    """Return the SDK class or skip the test if older azure-ai-projects lacks it."""
    from azure.ai.projects import models as projects_models

    cls = getattr(projects_models, name, None)
    if cls is None:
        pytest.skip(f"azure-ai-projects in this environment does not expose {name!r}.")
    return cls


@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_get_azure_ai_search_tool() -> None:
    """Azure AI Search tool factory builds the nested resource correctly."""
    azure_ai_search_tool_cls = _skip_if_sdk_class_missing("AzureAISearchTool")

    tool_obj = FoundryChatClient.get_azure_ai_search_tool(
        index_connection_id="conn-1",
        index_name="my-index",
        query_type="vector_semantic_hybrid",
        top_k=5,
        filter="category eq 'docs'",
    )
    assert isinstance(tool_obj, azure_ai_search_tool_cls)
    indexes = tool_obj.azure_ai_search.indexes
    assert len(indexes) == 1
    index = indexes[0]
    assert index.project_connection_id == "conn-1"
    assert index.index_name == "my-index"
    assert index.query_type == "vector_semantic_hybrid"
    assert index.top_k == 5
    assert index.filter == "category eq 'docs'"


@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_get_sharepoint_tool() -> None:
    """SharePoint tool factory wires the connection through nested params."""
    sharepoint_tool_cls = _skip_if_sdk_class_missing("SharepointPreviewTool")

    tool_obj = FoundryChatClient.get_sharepoint_tool(connection_id="sp-conn")
    assert isinstance(tool_obj, sharepoint_tool_cls)
    connections = tool_obj.sharepoint_grounding_preview.project_connections
    assert connections is not None
    assert len(connections) == 1
    assert connections[0].project_connection_id == "sp-conn"


@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_get_fabric_tool() -> None:
    """Fabric tool factory wires the connection through nested params."""
    fabric_tool_cls = _skip_if_sdk_class_missing("MicrosoftFabricPreviewTool")

    tool_obj = FoundryChatClient.get_fabric_tool(connection_id="fab-conn")
    assert isinstance(tool_obj, fabric_tool_cls)
    connections = tool_obj.fabric_dataagent_preview.project_connections
    assert connections is not None
    assert len(connections) == 1
    assert connections[0].project_connection_id == "fab-conn"


@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_get_memory_search_tool() -> None:
    """Memory search tool factory passes core fields through."""
    memory_tool_cls = _skip_if_sdk_class_missing("MemorySearchPreviewTool")

    tool_obj = FoundryChatClient.get_memory_search_tool(
        memory_store_name="store-1",
        scope="{{$userId}}",
        update_delay=600,
    )
    assert isinstance(tool_obj, memory_tool_cls)
    assert tool_obj.memory_store_name == "store-1"
    assert tool_obj.scope == "{{$userId}}"
    assert tool_obj.update_delay == 600


@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_get_computer_use_tool() -> None:
    """Computer use tool factory passes environment + display dimensions."""
    computer_use_cls = _skip_if_sdk_class_missing("ComputerUsePreviewTool")

    tool_obj = FoundryChatClient.get_computer_use_tool(
        environment="browser",
        display_width=1920,
        display_height=1080,
    )
    assert isinstance(tool_obj, computer_use_cls)
    assert tool_obj.environment == "browser"
    assert tool_obj.display_width == 1920
    assert tool_obj.display_height == 1080


def test_get_computer_tool_uses_non_preview_sdk_model() -> None:
    computer_tool_cls = _skip_if_sdk_class_missing("ComputerTool")

    tool = FoundryChatClient.get_computer_tool()
    assert isinstance(tool, computer_tool_cls)
    assert tool.type == "computer"
    assert isinstance(RawFoundryChatClient.get_computer_tool(), computer_tool_cls)


def test_foundry_computer_result_without_screenshot_is_rejected() -> None:
    mock_project_client = MagicMock()
    mock_project_client.get_openai_client.return_value = _make_mock_openai_client()
    client = FoundryChatClient(project_client=mock_project_client, model="test-model")
    result = Content.from_computer_tool_result(call_id="call_1")

    with pytest.raises(ChatClientInvalidRequestException, match="Computer results require a call_id and screenshot"):
        client._prepare_content_for_openai("tool", result)


def test_get_computer_tool_fails_only_when_invoked_with_older_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    from azure.ai.projects import models

    monkeypatch.delattr(models, "ComputerTool", raising=False)

    with pytest.raises(ImportError, match=r"ComputerTool from azure-ai-projects>=2\.3\.0") as exc_info:
        FoundryChatClient.get_computer_tool()
    assert "Upgrade azure-ai-projects to >=2.3.0 to use this tool." in str(exc_info.value)


@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_get_browser_automation_tool() -> None:
    """Browser automation tool factory wraps the connection id in the params type."""
    browser_tool_cls = _skip_if_sdk_class_missing("BrowserAutomationPreviewTool")

    tool_obj = FoundryChatClient.get_browser_automation_tool(connection_id="playwright-conn")
    assert isinstance(tool_obj, browser_tool_cls)
    assert tool_obj.browser_automation_preview.connection.project_connection_id == "playwright-conn"


@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_get_bing_custom_search_tool() -> None:
    """Bing custom search tool factory builds the nested search configuration."""
    bing_tool_cls = _skip_if_sdk_class_missing("BingCustomSearchPreviewTool")

    tool_obj = FoundryChatClient.get_bing_custom_search_tool(
        connection_id="bing-conn",
        instance_name="my-custom-config",
        market="en-US",
        count=10,
    )
    assert isinstance(tool_obj, bing_tool_cls)
    configs = tool_obj.bing_custom_search_preview.search_configurations
    assert len(configs) == 1
    config = configs[0]
    assert config.project_connection_id == "bing-conn"
    assert config.instance_name == "my-custom-config"
    assert config.market == "en-US"
    assert config.count == 10


@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_get_bing_grounding_tool() -> None:
    """Bing grounding tool factory builds the nested search configuration."""
    bing_tool_cls = _skip_if_sdk_class_missing("BingGroundingTool")

    tool_obj = FoundryChatClient.get_bing_grounding_tool(
        connection_id="bing-conn",
        market="en-US",
        set_lang="en",
        count=10,
        freshness="Day",
    )
    assert isinstance(tool_obj, bing_tool_cls)
    configs = tool_obj.bing_grounding.search_configurations
    assert len(configs) == 1
    config = configs[0]
    assert config.project_connection_id == "bing-conn"
    assert config.market == "en-US"
    assert config.set_lang == "en"
    assert config.count == 10
    assert config.freshness == "Day"


@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_get_a2a_tool() -> None:
    """A2A tool factory carries base_url, agent_card_path, and project_connection_id."""
    a2a_tool_cls = _skip_if_sdk_class_missing("A2APreviewTool")

    tool_obj = FoundryChatClient.get_a2a_tool(
        base_url="https://agent.example.com",
        agent_card_path="/.well-known/agent-card.json",
        project_connection_id="a2a-conn",
    )
    assert isinstance(tool_obj, a2a_tool_cls)
    assert tool_obj.base_url == "https://agent.example.com"
    assert tool_obj.agent_card_path == "/.well-known/agent-card.json"
    assert tool_obj.project_connection_id == "a2a-conn"


_FOUNDRY_TOOLS_FACTORY_CASES: list[tuple[str, str, dict[str, Any]]] = [
    ("get_azure_ai_search_tool", "AzureAISearchTool", {"index_connection_id": "c", "index_name": "i"}),
    (
        "get_bing_grounding_tool",
        "BingGroundingTool",
        {"connection_id": "c"},
    ),
]

_FOUNDRY_PREVIEW_TOOLS_FACTORY_CASES: list[tuple[str, str, dict[str, Any]]] = [
    ("get_sharepoint_tool", "SharepointPreviewTool", {"connection_id": "c"}),
    ("get_fabric_tool", "MicrosoftFabricPreviewTool", {"connection_id": "c"}),
    (
        "get_memory_search_tool",
        "MemorySearchPreviewTool",
        {"memory_store_name": "s", "scope": "u"},
    ),
    (
        "get_computer_use_tool",
        "ComputerUsePreviewTool",
        {"environment": "browser", "display_width": 1, "display_height": 1},
    ),
    ("get_browser_automation_tool", "BrowserAutomationPreviewTool", {"connection_id": "c"}),
    (
        "get_bing_custom_search_tool",
        "BingCustomSearchPreviewTool",
        {"connection_id": "c", "instance_name": "i"},
    ),
    ("get_a2a_tool", "A2APreviewTool", {"base_url": "https://a.example.com"}),
]


@pytest.mark.filterwarnings("ignore::FutureWarning")
@pytest.mark.parametrize("factory_name, sdk_class_name, kwargs", _FOUNDRY_TOOLS_FACTORY_CASES)
def test_foundry_tools_factories_are_marked(factory_name: str, sdk_class_name: str, kwargs: dict[str, Any]) -> None:
    """Factories wrapping GA Foundry tool SDK classes carry FOUNDRY_TOOLS metadata."""
    _skip_if_sdk_class_missing(sdk_class_name)
    factory = getattr(FoundryChatClient, factory_name)
    assert getattr(factory, "__feature_stage__", None) == "experimental"
    assert getattr(factory, "__feature_id__", None) == "FOUNDRY_TOOLS"
    assert factory(**kwargs) is not None


@pytest.mark.filterwarnings("ignore::FutureWarning")
@pytest.mark.parametrize("factory_name, sdk_class_name, kwargs", _FOUNDRY_PREVIEW_TOOLS_FACTORY_CASES)
def test_foundry_preview_tools_factories_are_marked(
    factory_name: str, sdk_class_name: str, kwargs: dict[str, Any]
) -> None:
    """Factories wrapping preview Foundry tool SDK classes carry FOUNDRY_PREVIEW_TOOLS metadata."""
    _skip_if_sdk_class_missing(sdk_class_name)
    factory = getattr(FoundryChatClient, factory_name)
    assert getattr(factory, "__feature_stage__", None) == "experimental"
    assert getattr(factory, "__feature_id__", None) == "FOUNDRY_PREVIEW_TOOLS"
    assert factory(**kwargs) is not None


def test_parse_chunk_surfaces_oauth_consent_request() -> None:
    """An oauth_consent_request output item surfaces as Content with consent_link."""

    mock_project = MagicMock()
    mock_openai = _make_mock_openai_client()
    mock_project.get_openai_client.return_value = mock_openai

    client = RawFoundryChatClient(
        project_client=mock_project,
        model="test-model",
    )

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_item = MagicMock()
    mock_item.type = "oauth_consent_request"
    mock_item.consent_link = "https://connector.consent.azure-apihub.net/login?data=abc123"
    mock_item.id = "oauth-item-1"
    mock_event.item = mock_item
    mock_event.output_index = 0

    update = client._parse_chunk_from_openai(mock_event, {}, {})

    consent_contents = [c for c in update.contents if c.type == "oauth_consent_request"]
    assert len(consent_contents) == 1
    assert consent_contents[0].consent_link == "https://connector.consent.azure-apihub.net/login?data=abc123"
    assert update.role == "assistant"
    assert update.raw_representation is mock_event
    assert update.model == "test-model"


def test_parse_chunk_skips_non_https_oauth_consent() -> None:
    """An oauth_consent_request with a non-HTTPS link is rejected."""

    mock_project = MagicMock()
    mock_openai = _make_mock_openai_client()
    mock_project.get_openai_client.return_value = mock_openai

    client = RawFoundryChatClient(
        project_client=mock_project,
        model="test-model",
    )

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_item = MagicMock()
    mock_item.type = "oauth_consent_request"
    mock_item.consent_link = "http://insecure.example.com/login"
    mock_item.id = "oauth-item-2"
    mock_event.item = mock_item
    mock_event.output_index = 0

    update = client._parse_chunk_from_openai(mock_event, {}, {})

    consent_contents = [c for c in update.contents if c.type == "oauth_consent_request"]
    assert len(consent_contents) == 0


def test_parse_chunk_handles_missing_consent_link() -> None:
    """An oauth_consent_request without a consent_link produces no content."""

    mock_project = MagicMock()
    mock_openai = _make_mock_openai_client()
    mock_project.get_openai_client.return_value = mock_openai

    client = RawFoundryChatClient(
        project_client=mock_project,
        model="test-model",
    )

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_item = MagicMock()
    mock_item.type = "oauth_consent_request"
    mock_item.consent_link = None
    mock_item.id = "oauth-item-3"
    mock_event.item = mock_item
    mock_event.output_index = 0

    update = client._parse_chunk_from_openai(mock_event, {}, {})

    consent_contents = [c for c in update.contents if c.type == "oauth_consent_request"]
    assert len(consent_contents) == 0


def test_parse_chunk_handles_empty_string_consent_link() -> None:
    """An oauth_consent_request with empty-string consent_link produces no content."""

    mock_project = MagicMock()
    mock_openai = _make_mock_openai_client()
    mock_project.get_openai_client.return_value = mock_openai

    client = RawFoundryChatClient(
        project_client=mock_project,
        model="test-model",
    )

    mock_event = MagicMock()
    mock_event.type = "response.output_item.added"
    mock_item = MagicMock()
    mock_item.type = "oauth_consent_request"
    mock_item.consent_link = ""
    mock_item.id = "oauth-item-4"
    mock_event.item = mock_item
    mock_event.output_index = 0

    update = client._parse_chunk_from_openai(mock_event, {}, {})

    consent_contents = [c for c in update.contents if c.type == "oauth_consent_request"]
    assert len(consent_contents) == 0


def test_parse_chunk_delegates_non_oauth_events_to_super() -> None:
    """Non-oauth events are delegated to super()._parse_chunk_from_openai()."""

    mock_project = MagicMock()
    mock_openai = _make_mock_openai_client()
    mock_project.get_openai_client.return_value = mock_openai

    client = RawFoundryChatClient(
        project_client=mock_project,
        model="test-model",
    )

    mock_event = MagicMock()
    mock_event.type = "response.output_text.delta"

    with patch.object(
        RawOpenAIChatClient,
        "_parse_chunk_from_openai",
        return_value=MagicMock(),
    ) as mock_super:
        client._parse_chunk_from_openai(mock_event, {}, {})
        mock_super.assert_called_once_with(mock_event, {}, {}, None)


def test_parse_chunk_surfaces_oauth_consent_requested_event() -> None:
    """A top-level response.oauth_consent_requested event surfaces as Content."""

    mock_project = MagicMock()
    mock_openai = _make_mock_openai_client()
    mock_project.get_openai_client.return_value = mock_openai

    client = RawFoundryChatClient(
        project_client=mock_project,
        model="test-model",
    )

    mock_event = MagicMock()
    mock_event.type = "response.oauth_consent_requested"
    mock_event.consent_link = "https://connector.consent.azure-apim.net/authorize?code=xyz"
    mock_event.id = "consent-event-1"

    update = client._parse_chunk_from_openai(mock_event, {}, {})

    consent_contents = [c for c in update.contents if c.type == "oauth_consent_request"]
    assert len(consent_contents) == 1
    assert consent_contents[0].consent_link == "https://connector.consent.azure-apim.net/authorize?code=xyz"
    assert update.role == "assistant"
    assert update.raw_representation is mock_event


@pytest.mark.parametrize("allowed_origins", [None, [], ["https://consent-host.example.com"]])
async def test_get_response_non_streaming_surfaces_oauth_consent_request(allowed_origins: list[str] | None) -> None:
    """A non-streaming response carrying an oauth_consent_request output item surfaces the consent link."""

    def handle_request(request: Any) -> Any:
        return _OPENAI_HTTPX.Response(
            200,
            json={
                "id": "resp_consent",
                "object": "response",
                "created_at": 0,
                "model": "test-model",
                "status": "incomplete",
                "output": [
                    {
                        "type": "oauth_consent_request",
                        "id": "oauth-item-1",
                        "consent_link": "https://consent-host.example.com/login?data=abc123",
                        "server_label": "github",
                    }
                ],
            },
        )

    async with AsyncOpenAI(
        api_key="test-key",
        base_url="https://example.test/v1",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handle_request)),
    ) as async_client:
        project_client = MagicMock()
        project_client.get_openai_client.return_value = async_client
        client = FoundryChatClient(
            project_client=project_client, model="test-model", allowed_oauth_consent_origins=allowed_origins
        )
        response = await client.get_response([Message(role="user", contents=["List my repos"])])

    consent_contents = [c for m in response.messages for c in m.contents if c.type == "oauth_consent_request"]
    assert [content.consent_link for content in consent_contents] == (
        ["https://consent-host.example.com/login?data=abc123"] if allowed_origins else []
    )


def test_agent_accepts_foundry_chat_clients() -> None:
    mock_project = MagicMock()
    mock_openai = _make_mock_openai_client()
    mock_project.get_openai_client.return_value = mock_openai

    raw_client = RawFoundryChatClient(project_client=mock_project, model="test-model")
    raw_agent = Agent(client=raw_client, instructions="test agent")
    assert raw_agent.client is raw_client

    client = FoundryChatClient(project_client=mock_project, model="test-model")
    agent = Agent(client=client, instructions="test agent")
    assert agent.client is client


_CONCURRENCY_MARKERS = ("first", "second")


def _concurrency_response(marker: str, model: str) -> dict[str, Any]:
    return {
        "id": f"response-{marker}",
        "created_at": 0,
        "model": model,
        "object": "response",
        "output": [
            {
                "id": f"function-{marker}",
                "type": "function_call",
                "call_id": f"call-{marker}",
                "name": "remote_lookup",
                "arguments": json.dumps({"prompt": marker}),
                "status": "completed",
            },
            {
                "id": f"message-{marker}",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": f"response for {marker}",
                        "annotations": [],
                        "logprobs": [],
                    }
                ],
            },
        ],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "status": "completed",
    }


def _concurrency_stream_events(marker: str, model: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "sequence_number": 0,
            "item": {
                "id": f"function-{marker}",
                "type": "function_call",
                "call_id": f"call-{marker}",
                "name": "remote_lookup",
                "arguments": "",
                "status": "in_progress",
            },
        },
        {
            "type": "response.function_call_arguments.delta",
            "item_id": f"function-{marker}",
            "output_index": 0,
            "sequence_number": 1,
            "delta": json.dumps({"prompt": marker}),
        },
        {
            "type": "response.output_text.delta",
            "content_index": 0,
            "delta": f"response for {marker}",
            "item_id": f"message-{marker}",
            "logprobs": [],
            "output_index": 1,
            "sequence_number": 2,
        },
        {
            "type": "response.completed",
            "sequence_number": 3,
            "response": _concurrency_response(marker, model),
        },
    ]


class _ResponsesTransport:
    def __init__(self, model: str) -> None:
        self.model = model
        self.requests: dict[str, list[dict[str, Any]]] = {marker: [] for marker in _CONCURRENCY_MARKERS}
        self.active_requests = 0
        self.max_active_requests = 0
        self._both_calls_started = asyncio.Event()

    async def __call__(self, request: Any) -> Any:
        body = request.content.decode()
        marker = next((marker for marker in _CONCURRENCY_MARKERS if marker in body), None)
        if marker is None:
            raise AssertionError(f"Expected one of {_CONCURRENCY_MARKERS} in the request body: {body[:200]!r}")
        self.requests[marker].append(json.loads(body))
        self.active_requests += 1
        self.max_active_requests = max(self.max_active_requests, self.active_requests)
        if self.active_requests == 2:
            self._both_calls_started.set()
        try:
            try:
                await asyncio.wait_for(self._both_calls_started.wait(), timeout=5)
            except TimeoutError as exc:
                raise AssertionError("Concurrent chat requests did not overlap within 5 seconds") from exc
            if self.requests[marker][-1].get("stream"):
                content = "".join(
                    f"data: {json.dumps(event)}\n\n" for event in _concurrency_stream_events(marker, self.model)
                )
                return _OPENAI_HTTPX.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=f"{content}data: [DONE]\n\n",
                )
            return _OPENAI_HTTPX.Response(200, json=_concurrency_response(marker, self.model))
        finally:
            self.active_requests -= 1


class _ProjectClient:
    def __init__(self, client: AsyncOpenAI) -> None:
        self._client = client

    def get_openai_client(self, **kwargs: Any) -> AsyncOpenAI:
        del kwargs
        return self._client


def _build_concurrency_client(
    provider: str,
    model: str,
    transport: _ResponsesTransport,
) -> tuple[OpenAIChatClient[Any] | FoundryChatClient, AsyncOpenAI]:
    async_client = AsyncOpenAI(
        api_key="test-key",
        base_url="https://example.test/v1",
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(transport)),
    )
    function_invocation_configuration: FunctionInvocationConfiguration = {"enabled": False}
    if provider == "foundry":
        project_client = _ProjectClient(async_client)
        return (
            FoundryChatClient(
                project_client=cast(Any, project_client),
                model=model,
                function_invocation_configuration=function_invocation_configuration,
            ),
            async_client,
        )
    return (
        OpenAIChatClient(
            model=model,
            async_client=async_client,
            function_invocation_configuration=function_invocation_configuration,
        ),
        async_client,
    )


async def _run_concurrent_agent(
    client: OpenAIChatClient[Any] | FoundryChatClient,
    prompt: str,
    *,
    stream: bool,
) -> tuple[str, set[str], set[str], AgentSession]:
    agent = Agent(client=client)
    session = agent.get_session(service_session_id=f"previous-{prompt}")
    if stream:
        text_parts: list[str] = []
        call_ids: set[str] = set()
        arguments: set[str] = set()
        async for update in agent.run(prompt, session=session, stream=True):
            for content in update.contents:
                if content.type == "text" and content.text is not None:
                    text_parts.append(content.text)
                elif content.type == "function_call" and content.call_id is not None:
                    call_ids.add(content.call_id)
                    arguments.add(str(content.arguments))
        return "".join(text_parts), call_ids, arguments, session

    response = await agent.run(prompt, session=session, stream=False)
    call_contents = [
        content for message in response.messages for content in message.contents if content.type == "function_call"
    ]
    return (
        response.text,
        {content.call_id for content in call_contents if content.call_id is not None},
        {str(content.arguments) for content in call_contents},
        session,
    )


@pytest.mark.parametrize("provider", ["openai", "foundry"])
@pytest.mark.parametrize(
    ("first_stream", "second_stream"),
    [(False, False), (True, True), (True, False)],
    ids=["non-streaming", "streaming", "mixed"],
)
async def test_shared_chat_client_keeps_concurrent_agent_runs_isolated(
    provider: str,
    first_stream: bool,
    second_stream: bool,
) -> None:
    model = "test-model"
    transport = _ResponsesTransport(model)
    client, async_client = _build_concurrency_client(provider, model, transport)

    try:
        first, second = await asyncio.gather(
            _run_concurrent_agent(client, "first", stream=first_stream),
            _run_concurrent_agent(client, "second", stream=second_stream),
        )
    finally:
        await async_client.close()

    first_text, first_call_ids, first_arguments, first_session = first
    second_text, second_call_ids, second_arguments, second_session = second
    assert first_text == "response for first"
    assert second_text == "response for second"
    assert first_call_ids == {"call-first"}
    assert second_call_ids == {"call-second"}
    assert json.dumps({"prompt": "first"}) in first_arguments
    assert json.dumps({"prompt": "second"}) in second_arguments
    assert transport.requests["first"][0]["previous_response_id"] == "previous-first"
    assert transport.requests["second"][0]["previous_response_id"] == "previous-second"
    assert all("second" not in json.dumps(request) for request in transport.requests["first"])
    assert all("first" not in json.dumps(request) for request in transport.requests["second"])
    assert first_session.service_session_id == "response-first"
    assert second_session.service_session_id == "response-second"
    assert transport.max_active_requests == 2


async def test_multi_message_response_attaches_reasoning_replay_to_owning_message() -> None:
    """Reasoning replay data must land on the message that owns the reasoning content.

    #9768 made multi-message responses possible (e.g. preamble + follow-up message).
    A reasoning item that trails the last message is parsed into that message, but
    the Foundry replay attachment only searched ``messages[0]``: it appended a
    duplicate empty reasoning content there while the real reasoning content in the
    later message kept no replay payload.
    """
    from openai.types.responses.response_output_message import ResponseOutputMessage
    from openai.types.responses.response_output_text import ResponseOutputText
    from openai.types.responses.response_reasoning_item import ResponseReasoningItem

    def message_item(item_id: str, text: str) -> ResponseOutputMessage:
        return ResponseOutputMessage.model_construct(
            type="message",
            id=item_id,
            role="assistant",
            status="completed",
            content=[ResponseOutputText.model_construct(type="output_text", text=text, annotations=[])],
        )

    reasoning_item = ResponseReasoningItem.model_construct(
        type="reasoning",
        id="rs_trailing",
        response_id="response_123",
        summary=[],
        content=[],
    )

    mock_response = MagicMock(
        id="response_123",
        model="test-model",
        created_at=1000000000,
        metadata={},
        output_parsed=None,
        output=[message_item("message_0", "A"), message_item("message_1", "B"), reasoning_item],
        usage=None,
        finish_reason=None,
        conversation=None,
        status="completed",
    )

    async def create_response(**kwargs: Any) -> Any:
        return _as_raw(mock_response)

    mock_openai_client = _make_mock_openai_client()
    mock_openai_client.responses.with_raw_response.create.side_effect = create_response
    project_client = MagicMock()
    project_client.get_openai_client.return_value = mock_openai_client
    client = FoundryChatClient(project_client=project_client, model="test-model")

    response = await client.get_response([Message(role="user", contents=["Hello"])])

    assert [message.text for message in response.messages] == ["A", "B"]
    reasoning_contents = [
        content for message in response.messages for content in message.contents if content.type == "text_reasoning"
    ]
    assert len(reasoning_contents) == 1, [
        (message.message_id, content.type, content.id) for message in response.messages for content in message.contents
    ]
    assert reasoning_contents[0].id == "rs_trailing"
    assert reasoning_contents[0].additional_properties.get("__foundry_reasoning_replay_item__") is not None
    # Pin the owning message: a flattened check would also pass if the reasoning
    # content (with its replay payload) were attached to message_0 instead.
    owning_message_ids = [
        message.message_id
        for message in response.messages
        if any(content.type == "text_reasoning" for content in message.contents)
    ]
    assert owning_message_ids == ["message_1"]
