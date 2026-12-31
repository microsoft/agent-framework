# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import inspect
import json
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from importlib import import_module
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from agent_framework import (
    Agent,
    AgentExecutor,
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    ChatContext,
    ChatMiddleware,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    FunctionInvocationContext,
    FunctionMiddleware,
    Message,
    MiddlewareTermination,
    WorkflowBuilder,
    tool,
)
from agent_framework._types import ResponseStream
from agent_framework.foundry import FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY
from agent_framework_ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore
from agent_framework_openai._chat_client import RawOpenAIChatClient
from agent_framework_openai._feature_usage import FeatureIndex as OpenAIFeatureIndex
from azure.ai.projects import models as projects_models
from azure.core.exceptions import ResourceNotFoundError
from azure.identity import AzureCliCredential
from azure.identity.aio import AzureCliCredential as AsyncAzureCliCredential
from openai import AsyncOpenAI, DefaultAsyncHttpxClient
from pydantic import BaseModel

from agent_framework_foundry._agent import (
    FoundryAgent,
    RawFoundryAgent,
    RawFoundryAgentChatClient,
    _FoundryAgentChatClient,
)
from agent_framework_foundry._chat_client import FoundryChatClient, RawFoundryChatClient
from agent_framework_foundry._feature_usage import FeatureIndex, FeatureUsagePolicy

_OPENAI_HTTPX = cast(Any, import_module(DefaultAsyncHttpxClient.__mro__[1].__module__.partition(".")[0]))

skip_if_foundry_agent_integration_tests_disabled = pytest.mark.skipif(
    os.getenv("FOUNDRY_PROJECT_ENDPOINT", "") in ("", "https://test-project.services.ai.azure.com/")
    or os.getenv("FOUNDRY_AGENT_NAME", "") == "",
    reason="No real FOUNDRY_PROJECT_ENDPOINT or FOUNDRY_AGENT_NAME provided; skipping integration tests.",
)

_FOUNDRY_AZURE_AI_SEARCH_MODEL_ENV_VARS = (
    "FOUNDRY_AZURE_AI_SEARCH_MODEL",
    "OPENAI_MODEL",
    "AZURE_OPENAI_MODEL",
    "AZURE_OPENAI_CHAT_MODEL",
    "FOUNDRY_MODEL",
)


def test_raw_foundry_agent_chat_client_does_not_mark_openai_feature() -> None:
    assert RawOpenAIChatClient._FEATURE_USAGE_INDEX is OpenAIFeatureIndex.OPENAI
    assert RawFoundryAgentChatClient._FEATURE_USAGE_INDEX is FeatureIndex.FOUNDRY_AGENT


@pytest.mark.parametrize(
    "client_type", [RawFoundryChatClient, FoundryChatClient, RawFoundryAgentChatClient, _FoundryAgentChatClient]
)
@pytest.mark.parametrize("injected_project", [False, True])
@pytest.mark.parametrize("timeout", [None, 60.0])
async def test_foundry_chat_client_context_ownership(
    client_type, injected_project: bool, timeout: float | None
) -> None:
    sdk_client = AsyncOpenAI(api_key="test-key")
    project = MagicMock()
    project.get_openai_client.return_value = sdk_client
    project.close = AsyncMock()
    credential = MagicMock()
    kwargs: dict[str, Any] = (
        {"agent_name": "test-agent"} if issubclass(client_type, RawFoundryAgentChatClient) else {"model": "test-model"}
    )
    module = "_agent" if "agent_name" in kwargs else "_chat_client"
    with patch(f"agent_framework_foundry.{module}.AIProjectClient", return_value=project):
        client = client_type(
            project_endpoint="https://test.services.ai.azure.com/api/projects/test",
            project_client=project if injected_project else None,
            credential=credential,
            timeout=timeout,
            **kwargs,
        )
    with patch.object(client.client, "close", wraps=client.client.close) as close:
        async with client as entered:
            assert entered is client
            assert not sdk_client.is_closed()
        await client.close()
        close.assert_awaited_once()
    assert sdk_client.is_closed()
    assert project.close.await_count == (0 if injected_project else 1)
    credential.close.assert_not_called()


@pytest.mark.parametrize("client_type", [RawFoundryChatClient, RawFoundryAgentChatClient])
async def test_foundry_chat_client_closes_project_when_openai_close_fails(client_type) -> None:
    sdk_client = MagicMock(spec=AsyncOpenAI)
    sdk_client.close = AsyncMock(side_effect=RuntimeError("close failed"))
    project = MagicMock()
    project.get_openai_client.return_value = sdk_client
    project.close = AsyncMock()
    kwargs: dict[str, Any] = (
        {"agent_name": "test-agent"} if issubclass(client_type, RawFoundryAgentChatClient) else {"model": "test-model"}
    )
    module = "_agent" if "agent_name" in kwargs else "_chat_client"
    with patch(f"agent_framework_foundry.{module}.AIProjectClient", return_value=project):
        client = client_type(
            project_endpoint="https://test.services.ai.azure.com/api/projects/test",
            credential=MagicMock(),
            **kwargs,
        )
    with pytest.raises(RuntimeError, match="close failed"):
        async with client:
            pass
    sdk_client.close.assert_awaited_once()
    project.close.assert_awaited_once()


def _get_foundry_azure_ai_search_model() -> str | None:
    """Return the model/deployment to use for local Azure AI Search integration validation."""
    return next((os.environ[key] for key in _FOUNDRY_AZURE_AI_SEARCH_MODEL_ENV_VARS if os.getenv(key)), None)


skip_if_foundry_azure_ai_search_integration_tests_disabled = pytest.mark.skipif(
    os.getenv("FOUNDRY_PROJECT_ENDPOINT", "") in ("", "https://test-project.services.ai.azure.com/")
    or os.getenv("AZURE_SEARCH_INDEX_NAME", "") == ""
    or _get_foundry_azure_ai_search_model() is None,
    reason="No live Foundry project, Azure Search index, or model provided for Azure AI Search integration tests.",
)

_FOUNDRY_AGENT_ENV_VARS = (
    "FOUNDRY_PROJECT_ENDPOINT",
    "FOUNDRY_AGENT_NAME",
    "FOUNDRY_AGENT_VERSION",
    "FOUNDRY_AZURE_AI_SEARCH_AGENT_NAME",
    "FOUNDRY_AZURE_AI_SEARCH_AGENT_VERSION",
    "FOUNDRY_AZURE_AI_SEARCH_MODEL",
)


@pytest.fixture(autouse=True)
def clear_foundry_agent_settings_env(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Prevent unit tests from inheriting Foundry agent settings from the shell."""

    if request.node.get_closest_marker("integration") is not None:
        return

    for env_var in _FOUNDRY_AGENT_ENV_VARS:
        monkeypatch.delenv(env_var, raising=False)


def test_raw_foundry_agent_chat_client_init_requires_agent_name() -> None:
    """Test that agent_name is required."""

    with pytest.raises(ValueError, match="Agent name is required"):
        RawFoundryAgentChatClient(
            project_client=MagicMock(),
        )


def test_raw_foundry_agent_chat_client_init_with_agent_name() -> None:
    """Test construction with agent_name and project_client without preview agent binding."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
        agent_version="1.0",
    )

    assert client.agent_name == "test-agent"
    assert client.agent_version == "1.0"
    mock_project.get_openai_client.assert_called_once_with()


def test_raw_foundry_agent_chat_client_creates_project_client_with_feature_policy() -> None:
    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    with patch("agent_framework_foundry._agent.AIProjectClient", return_value=mock_project) as factory:
        RawFoundryAgentChatClient(
            project_endpoint="https://test-project.services.ai.azure.com",
            credential=MagicMock(),
            agent_name="test-agent",
        )

    policies = factory.call_args.kwargs["per_retry_policies"]
    assert len(policies) == 1
    assert isinstance(policies[0], FeatureUsagePolicy)
    assert "custom_hook_policy" not in factory.call_args.kwargs
    mock_project.get_openai_client.assert_called_once_with(http_client=ANY)


async def test_foundry_agent_basic_call_does_not_request_unsupported_encrypted_reasoning() -> None:
    """A Foundry agent call must not opt into encrypted reasoning unless the caller requests it."""
    mock_response = MagicMock()
    mock_response.id = "response_123"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.output = []
    mock_response.usage = None
    mock_response.finish_reason = None
    mock_response.conversation = None
    mock_response.status = "completed"
    mock_response.parse.return_value = mock_response
    mock_response.headers = {}

    async def create_response(**kwargs: Any) -> Any:
        if "reasoning.encrypted_content" in kwargs.get("include", []):
            raise ValueError("Encrypted content is not supported with this model.")
        return mock_response

    mock_openai = MagicMock()
    mock_openai.responses.with_raw_response.create = AsyncMock(side_effect=create_response)
    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = mock_openai
    client = RawFoundryAgentChatClient(project_client=mock_project, agent_name="test-agent")

    response = await client.get_response([Message(role="user", contents=["Hello"])])

    assert response.response_id == "response_123"


async def test_foundry_agent_preserves_caller_requested_encrypted_reasoning() -> None:
    """A caller can explicitly opt into encrypted reasoning on a capable Foundry deployment."""
    mock_response = MagicMock()
    mock_response.id = "response_123"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.output = []
    mock_response.usage = None
    mock_response.finish_reason = None
    mock_response.conversation = None
    mock_response.status = "completed"
    mock_response.parse.return_value = mock_response
    mock_response.headers = {}

    mock_openai = MagicMock()
    mock_openai.responses.with_raw_response.create = AsyncMock(return_value=mock_response)
    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = mock_openai
    client = RawFoundryAgentChatClient(project_client=mock_project, agent_name="test-agent")

    await client.get_response(
        [Message(role="user", contents=["Hello"])],
        options={"include": ["reasoning.encrypted_content"]},
    )

    await_args = mock_openai.responses.with_raw_response.create.await_args
    assert await_args is not None
    assert await_args.kwargs["include"] == ["reasoning.encrypted_content"]


def test_agent_accepts_raw_foundry_agent_chat_client() -> None:
    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
        agent_version="1.0",
    )

    agent = Agent(client=client, instructions="test agent")
    assert agent.client is client


def test_raw_foundry_agent_chat_client_init_passes_agent_name_when_preview_enabled() -> None:
    """Test preview-enabled clients bind the OpenAI client to the agent endpoint."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="hosted-agent",
        allow_preview=True,
        default_headers={"x-test": "1"},
    )

    assert client.agent_name == "hosted-agent"
    mock_project.get_openai_client.assert_called_once_with(
        agent_name="hosted-agent",
        default_headers={"x-test": "1"},
    )


def test_raw_foundry_agent_chat_client_init_uses_explicit_parameters() -> None:
    signature = inspect.signature(RawFoundryAgentChatClient.__init__)

    assert "default_headers" in signature.parameters
    assert "instruction_role" in signature.parameters
    assert "compaction_strategy" in signature.parameters
    assert "tokenizer" in signature.parameters
    assert "additional_properties" in signature.parameters
    assert "timeout" in signature.parameters
    assert all(parameter.kind != inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values())


def test_raw_foundry_agent_chat_client_init_applies_timeout_to_openai_client() -> None:
    """Test that timeout is applied via with_options without mutating the shared OpenAI client."""

    mock_project = MagicMock()
    openai_client_mock = MagicMock()
    openai_client_mock.timeout = 5.0
    mock_project.get_openai_client.return_value = openai_client_mock

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
        timeout=60.0,
    )

    openai_client_mock.with_options.assert_called_once_with(timeout=60.0)
    assert openai_client_mock.timeout == 5.0, "Original shared client must not be mutated"
    assert client.client is openai_client_mock.with_options.return_value


def test_raw_foundry_agent_chat_client_init_timeout_none_leaves_client_unchanged() -> None:
    """Test that timeout=None does not call with_options and leaves the shared client intact."""

    mock_project = MagicMock()
    openai_client_mock = MagicMock()
    openai_client_mock.timeout = 5.0
    mock_project.get_openai_client.return_value = openai_client_mock

    RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
        timeout=None,
    )

    openai_client_mock.with_options.assert_not_called()
    assert openai_client_mock.timeout == 5.0


def test_raw_foundry_agent_chat_client_init_applies_timeout_with_preview_enabled() -> None:
    """Test that timeout uses with_options even when allow_preview=True (hosted agent path)."""

    mock_project = MagicMock()
    openai_client_mock = MagicMock()
    openai_client_mock.timeout = 5.0
    mock_project.get_openai_client.return_value = openai_client_mock

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="hosted-agent",
        allow_preview=True,
        timeout=120.0,
    )

    openai_client_mock.with_options.assert_called_once_with(timeout=120.0)
    assert openai_client_mock.timeout == 5.0, "Original shared client must not be mutated"
    assert client.client is openai_client_mock.with_options.return_value


def test_raw_foundry_agent_chat_client_as_agent_preserves_client_type() -> None:
    """Test that as_agent() wraps the client in FoundryAgent using the same client class."""

    class CustomClient(RawFoundryAgentChatClient):
        pass

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = CustomClient(
        project_client=mock_project,
        agent_name="test-agent",
        agent_version="1.0",
    )

    agent = client.as_agent(instructions="You are helpful.")

    assert isinstance(agent, FoundryAgent)
    assert agent.name == "test-agent"
    assert isinstance(agent.client, CustomClient)
    assert agent.client.project_client is mock_project
    assert agent.client.agent_name == "test-agent"
    assert agent.client.agent_version == "1.0"

    named_agent = client.as_agent(name="display-name", instructions="You are helpful.")
    assert named_agent.name == "display-name"
    assert cast(Any, named_agent.client).agent_name == "test-agent"


@pytest.mark.parametrize("allowed_origins", [["https://consent.example.com"], []])
def test_raw_foundry_agent_chat_client_as_agent_preserves_consent_origins(allowed_origins: list[str]) -> None:
    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    client = RawFoundryAgentChatClient(
        project_client=mock_project, agent_name="test-agent", allowed_oauth_consent_origins=allowed_origins
    )

    agent = client.as_agent()

    assert cast(Any, agent.client)._allowed_oauth_consent_origins == frozenset(allowed_origins)


def test_raw_foundry_agent_chat_client_as_agent_uses_explicit_parameters() -> None:
    signature = inspect.signature(RawFoundryAgentChatClient.as_agent)

    assert "compaction_strategy" in signature.parameters
    assert "tokenizer" in signature.parameters
    assert "additional_properties" in signature.parameters
    assert all(parameter.kind != inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values())


async def test_raw_foundry_agent_chat_client_prepare_options_validates_tools() -> None:
    """Test that _prepare_options rejects non-FunctionTool objects."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )

    with pytest.raises(TypeError, match="Only FunctionTool objects are accepted"):
        await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={"tools": [{"type": "function", "function": {"name": "bad"}}]},
        )


async def test_raw_foundry_agent_chat_client_prepare_options_accepts_function_tools() -> None:
    """Test that _prepare_options accepts FunctionTool objects."""

    mock_project = MagicMock()
    mock_openai = MagicMock()
    mock_project.get_openai_client.return_value = mock_openai

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )

    @tool(approval_mode="never_require")
    def my_func() -> str:
        """A test function."""

        return "ok"

    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
        new_callable=AsyncMock,
        return_value={},
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={"tools": [my_func]},
        )

    # agent_reference is required so the Responses API can resolve model server-side; see #5582.
    assert result == {
        "extra_body": {"agent_reference": {"name": "test-agent", "type": "agent_reference"}},
    }


async def test_raw_foundry_agent_chat_client_prepare_options_strips_client_side_fields(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that _prepare_options strips client-side fields for Prompt Agent requests."""

    mock_project = MagicMock()
    mock_openai = MagicMock()
    mock_project.get_openai_client.return_value = mock_openai

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )

    @tool(approval_mode="never_require")
    def my_func() -> str:
        """A test function."""

        return "ok"

    with (
        patch(
            "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
            new_callable=AsyncMock,
            return_value={
                "model": "gpt-4.1",
                "tools": [{"type": "function", "function": {"name": "my_func"}}],
                "tool_choice": "auto",
                "parallel_tool_calls": True,
            },
        ),
        caplog.at_level("WARNING", logger="agent_framework.foundry"),
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={"tools": [my_func]},
        )

    assert "model" not in result
    assert "tools" not in result
    assert "tool_choice" not in result
    assert "parallel_tool_calls" not in result
    # agent_reference is required so the Responses API can resolve model server-side; see #5582.
    assert result == {
        "extra_body": {"agent_reference": {"name": "test-agent", "type": "agent_reference"}},
    }
    # A single warning is emitted because the caller supplied tools that cannot be sent (#5130).
    assert sum("cannot be sent when an agent is specified" in record.message for record in caplog.records) == 1


@pytest.mark.parametrize("allow_preview", [False, True], ids=["stable", "preview"])
async def test_raw_foundry_agent_chat_client_warns_when_explicit_tool_control_is_ignored(
    caplog: pytest.LogCaptureFixture,
    allow_preview: bool,
) -> None:
    """Pre-provisioned agents own tool selection, so explicit request overrides are ignored visibly."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
        allow_preview=allow_preview,
    )

    with (
        patch(
            "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
            new_callable=AsyncMock,
            return_value={
                "model": "gpt-4.1",
                "tool_choice": "none",
                "parallel_tool_calls": False,
            },
        ),
        caplog.at_level("WARNING", logger="agent_framework.foundry"),
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={"tool_choice": "none", "allow_multiple_tool_calls": False},
        )

    assert "tool_choice" not in result
    assert "parallel_tool_calls" not in result
    warning = next(record.message for record in caplog.records if "owns tool selection server-side" in record.message)
    assert "tool_choice" in warning
    assert "allow_multiple_tool_calls" in warning


@pytest.mark.parametrize("allow_preview", [False, True], ids=["stable", "preview"])
async def test_raw_foundry_agent_chat_client_does_not_warn_for_framework_default_tool_choice(
    caplog: pytest.LogCaptureFixture,
    allow_preview: bool,
) -> None:
    """The framework-generated auto mode must not be reported as caller intent."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
        allow_preview=allow_preview,
    )

    with (
        patch(
            "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
            new_callable=AsyncMock,
            return_value={"model": "gpt-4.1", "tool_choice": "auto"},
        ),
        caplog.at_level("WARNING", logger="agent_framework.foundry"),
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={"tool_choice": "auto"},
        )

    assert "tool_choice" not in result
    assert not any("owns tool selection server-side" in record.message for record in caplog.records)


async def test_raw_foundry_agent_chat_client_prepare_options_strips_tools_when_allow_preview(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Hosted-agent (allow_preview=True) requests must also strip tool fields.

    Regression test for https://github.com/microsoft/agent-framework/issues/5130. On the preview
    path the agent identity is injected via ``project_client.get_openai_client(agent_name=...)``,
    so an agent is still specified and the Foundry service rejects any ``tools`` in the body with
    HTTP 400 "Not allowed when agent is specified." The earlier fix (#5101) only stripped tools on
    the non-preview path, leaving this branch broken.
    """

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="hosted-agent",
        allow_preview=True,
    )

    @tool(approval_mode="never_require")
    def my_func() -> str:
        """A test function."""

        return "ok"

    with (
        patch(
            "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
            new_callable=AsyncMock,
            return_value={
                "model": "gpt-4.1",
                "tools": [{"type": "function", "function": {"name": "my_func"}}],
                "tool_choice": "auto",
                "parallel_tool_calls": True,
            },
        ),
        caplog.at_level("WARNING", logger="agent_framework.foundry"),
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={"tools": [my_func]},
        )

    # Tool fields must be gone even though allow_preview=True.
    assert "tools" not in result
    assert "tool_choice" not in result
    assert "parallel_tool_calls" not in result
    # Preview path keeps model and does not inject agent_reference (identity is on the OpenAI client).
    assert result["model"] == "gpt-4.1"
    assert "extra_body" not in result
    # Exactly one warning explaining that tools are dropped.
    assert sum("cannot be sent when an agent is specified" in record.message for record in caplog.records) == 1


async def test_raw_foundry_agent_chat_client_prepare_options_no_tool_warning_when_no_tools(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No warning should be emitted when the caller did not supply any tools."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )

    with (
        patch(
            "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
            new_callable=AsyncMock,
            return_value={"model": "gpt-4.1"},
        ),
        caplog.at_level("WARNING", logger="agent_framework.foundry"),
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={},
        )

    assert "tools" not in result
    assert not any("cannot be sent when an agent is specified" in record.message for record in caplog.records)


async def test_raw_foundry_agent_chat_client_prepare_options_warns_for_deprecated_isolation_key() -> None:
    """Test that isolation_key remains accepted as a deprecated no-op."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )

    with (
        patch(
            "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
            new_callable=AsyncMock,
            return_value={"model": "gpt-4.1"},
        ) as mock_prepare_options,
        pytest.warns(DeprecationWarning, match="isolation_key.*no longer has any effect"),
    ):
        await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={"isolation_key": "tenant-123"},
        )

    assert mock_prepare_options.await_args
    assert "isolation_key" not in mock_prepare_options.await_args.args[1]


async def test_raw_foundry_agent_chat_client_prepare_options_strips_model_for_hosted_session() -> None:
    """Test that model is stripped when using a hosted agent session (not a PromptAgent)."""

    mock_project = MagicMock()
    mock_openai = MagicMock()
    mock_project.get_openai_client.return_value = mock_openai

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )

    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
        new_callable=AsyncMock,
        return_value={
            "model": "gpt-4.1",
            "previous_response_id": "resp_abc",
            "extra_body": {"agent_session_id": "agent-session-123"},
        },
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={
                "conversation_id": "caresp_123",
                "extra_body": {"agent_session_id": "agent-session-123"},
            },
        )

    assert "model" not in result
    assert result["previous_response_id"] == "resp_abc"
    assert result["extra_body"]["agent_session_id"] == "agent-session-123"
    assert result["extra_body"]["agent_reference"] == {"name": "test-agent", "type": "agent_reference"}


async def test_raw_foundry_agent_chat_client_prepare_options_preserves_explicit_model_first_turn() -> None:
    """First-turn calls should keep an explicit caller-supplied model override."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )

    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
        new_callable=AsyncMock,
        return_value={"model": "gpt-4.1"},
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={"model": "gpt-4.1"},
        )

    assert result["model"] == "gpt-4.1"
    assert result["extra_body"] == {"agent_reference": {"name": "test-agent", "type": "agent_reference"}}


async def test_raw_foundry_agent_chat_client_prepare_options_injects_agent_reference_first_turn() -> None:
    """First-turn (no conversation_id) Prompt Agent calls must carry agent_reference in extra_body.

    Regression test for https://github.com/microsoft/agent-framework/issues/5582 — without this
    the Responses API rejects with "Missing required parameter: 'model'", because both ``model``
    and ``agent_reference`` are absent from the request body.
    """

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
        agent_version="2",
    )

    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
        new_callable=AsyncMock,
        return_value={"model": "gpt-4.1"},
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={},
        )

    assert result["extra_body"] == {
        "agent_reference": {"name": "test-agent", "type": "agent_reference", "version": "2"},
    }


async def test_raw_foundry_agent_chat_client_prepare_options_agent_reference_omits_version_when_unset() -> None:
    """When agent_version is unset, agent_reference should omit the version key entirely."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="hosted-agent",
    )

    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
        new_callable=AsyncMock,
        return_value={"model": "gpt-4.1"},
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={},
        )

    assert result["extra_body"] == {
        "agent_reference": {"name": "hosted-agent", "type": "agent_reference"},
    }


async def test_raw_foundry_agent_chat_client_prepare_options_skips_agent_reference_when_allow_preview() -> None:
    """Hosted-agent (allow_preview=True) requests must NOT add agent_reference in the body.

    The preview path injects the agent identity via ``project_client.get_openai_client(agent_name=...)``
    at the SDK wrapper level. Adding it again in extra_body would either duplicate or conflict
    with the wrapper's injection. Keep this gate aligned with the constructor branch in
    ``RawFoundryAgentChatClient.__init__``.
    """

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="hosted-agent",
        agent_version="3",
        allow_preview=True,
    )

    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
        new_callable=AsyncMock,
        return_value={"model": "gpt-4.1"},
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={},
        )

    # model is preserved for non-session requests (platform tolerates it for hosted agents)
    assert result["model"] == "gpt-4.1"
    # No extra_body at all is the cleanest signal — agent_reference must not be injected here.
    assert "extra_body" not in result


async def test_raw_foundry_agent_chat_client_prepare_options_respects_caller_agent_reference() -> None:
    """A caller-supplied extra_body['agent_reference'] should not be overwritten."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="default-agent",
    )

    caller_reference = {"name": "override-agent", "type": "agent_reference", "version": "5"}
    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
        new_callable=AsyncMock,
        return_value={"model": "gpt-4.1", "extra_body": {"agent_reference": caller_reference}},
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={"extra_body": {"agent_reference": caller_reference}},
        )

    assert "model" not in result
    assert result["extra_body"]["agent_reference"] == caller_reference


async def test_raw_foundry_agent_chat_client_prepare_options_preserves_model_for_resp_continuation() -> None:
    """Test that model is preserved when conversation_id is a resp_* continuation (HostedAgent v1 / v2-no-session)."""

    mock_project = MagicMock()
    mock_openai = MagicMock()
    mock_project.get_openai_client.return_value = mock_openai

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )

    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
        new_callable=AsyncMock,
        return_value={
            "model": "gpt-4.1",
            "previous_response_id": "resp_abc123",
        },
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={"conversation_id": "resp_abc123"},
        )

    # model preserved — resp_* is standard Responses API continuity, not a hosted session
    assert result["model"] == "gpt-4.1"
    # previous_response_id preserved — not stripped outside hosted session path
    assert result["previous_response_id"] == "resp_abc123"
    # no agent_session_id injected
    assert "extra_body" not in result or "agent_session_id" not in result.get("extra_body", {})


async def test_raw_foundry_agent_chat_client_prepare_options_preserves_both_session_ids() -> None:
    """Test that response continuation and hosted-agent session IDs are both forwarded."""

    mock_project = MagicMock()
    mock_openai = MagicMock()
    mock_project.get_openai_client.return_value = mock_openai

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )

    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
        new_callable=AsyncMock,
        return_value={
            "extra_body": {"custom": "value", "agent_session_id": "agent-session-123"},
            "previous_response_id": "caresp_123",
        },
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents="hi")],
            options={
                "conversation_id": "caresp_123",
                "extra_body": {"agent_session_id": "agent-session-123"},
            },
        )

    assert result["extra_body"] == {
        "custom": "value",
        "agent_session_id": "agent-session-123",
        "agent_reference": {"name": "test-agent", "type": "agent_reference"},
    }
    assert result["previous_response_id"] == "caresp_123"


def test_raw_foundry_agent_chat_client_parse_response_preserves_conversation_and_agent_session_ids() -> None:
    """Test that response continuation and hosted-agent session IDs remain separate."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )

    parsed = ChatResponse(conversation_id="caresp_123")
    response = SimpleNamespace(agent_session_id="agent-session-123")
    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._parse_response_from_openai",
        return_value=parsed,
    ):
        result = client._parse_response_from_openai(
            response=response,
            options={},
        )

    assert result.conversation_id == "caresp_123"
    assert result.additional_properties["agent_session_id"] == "agent-session-123"


def test_raw_foundry_agent_chat_client_parse_chunk_preserves_conversation_and_agent_session_ids() -> None:
    """Test that streaming continuation and hosted-agent session IDs remain separate."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )

    parsed = ChatResponseUpdate(conversation_id="caresp_123")
    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._parse_chunk_from_openai",
        return_value=parsed,
    ):
        result = client._parse_chunk_from_openai(
            event=SimpleNamespace(
                type="response.created",
                response=SimpleNamespace(agent_session_id="agent-session-123"),
            ),
            options={},
            function_call_ids={},
        )

    assert result.conversation_id == "caresp_123"
    assert result.additional_properties
    assert result.additional_properties["agent_session_id"] == "agent-session-123"


def test_raw_foundry_agent_chat_client_check_model_presence_is_noop() -> None:
    """Test that _check_model_presence does nothing (model is on service)."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )

    options: dict[str, Any] = {}
    client._check_model_presence(options)
    assert "model" not in options


def test_foundry_agent_chat_client_init() -> None:
    """Test construction of the full-middleware client."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = _FoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
        agent_version="1.0",
    )

    assert client.agent_name == "test-agent"


def test_foundry_agent_filtered_function_invocation_skips_structured_parse() -> None:
    """The Foundry agent's outer finalizer must preserve filtered output."""

    class StructuredOutput(BaseModel):
        location: str

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    client = _FoundryAgentChatClient(project_client=mock_project, agent_name="test-agent")
    response = client._finalize_function_invocation_updates(
        [
            ChatResponseUpdate(
                contents=[Content.from_text('{"location":"Seattle')],
                finish_reason="content_filter",
            )
        ],
        response_format=StructuredOutput,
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


def test_foundry_agent_function_invocation_retains_sdk_parsed_value() -> None:
    """Keep the SDK-selected model instead of parsing concatenated function-loop text."""

    class StructuredOutput(BaseModel):
        location: str

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    client = _FoundryAgentChatClient(project_client=mock_project, agent_name="test-agent")
    expected = StructuredOutput(location="Seattle")
    parsed_response = MagicMock(output_parsed=expected)

    with patch.object(client, "_parse_terminal_response_from_updates", return_value=parsed_response):
        response = client._finalize_function_invocation_updates(
            [
                ChatResponseUpdate(
                    contents=[Content.from_text(expected.model_dump_json())],
                    message_id="same-message",
                ),
                ChatResponseUpdate(
                    contents=[Content.from_text(StructuredOutput(location="Paris").model_dump_json())],
                    message_id="same-message",
                    finish_reason="stop",
                ),
            ],
            response_format=StructuredOutput,
        )

    actual_error: Exception | None = None
    try:
        actual_value = response.value
    except Exception as ex:
        actual_error = ex
        actual_value = None
    assert actual_value == expected, f"expected SDK-parsed value {expected!r}; got {actual_value!r} ({actual_error!r})"


def test_foundry_agent_run_retains_sdk_parsed_value() -> None:
    """Agent.run keeps the SDK-selected model across streamed update aggregation."""

    class StructuredOutput(BaseModel):
        location: str

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    client = _FoundryAgentChatClient(project_client=mock_project, agent_name="test-agent")
    expected = StructuredOutput(location="Seattle")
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
            contents=[Content.from_text(StructuredOutput(location="Paris").model_dump_json())],
            raw_representation=ChatResponseUpdate(
                contents=[Content.from_text(StructuredOutput(location="Paris").model_dump_json())],
                message_id="same-message",
                finish_reason="stop",
            ),
        ),
    ]

    with patch.object(client, "_parse_terminal_response_from_updates", return_value=parsed_response):
        response = client._finalize_agent_response_updates(updates, response_format=StructuredOutput)

    actual_error: Exception | None = None
    try:
        actual_value = response.value
    except Exception as ex:
        actual_error = ex
        actual_value = None
    assert actual_value == expected, (
        f"expected Agent.run SDK-parsed value {expected!r}; got {actual_value!r} ({actual_error!r})"
    )


def test_foundry_agent_function_invocation_uses_final_non_null_finish_reason() -> None:
    """A later successful model turn retains structured parsing after a filtered tool turn."""

    class StructuredOutput(BaseModel):
        location: str

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    client = _FoundryAgentChatClient(project_client=mock_project, agent_name="test-agent")
    response = client._finalize_function_invocation_updates(
        [
            ChatResponseUpdate(
                contents=[Content.from_text('{"location":"blocked')],
                message_id="filtered-turn",
                finish_reason="content_filter",
            ),
            ChatResponseUpdate(
                contents=[Content.from_text('{"location":"Seattle"}')],
                message_id="final-turn",
                finish_reason="stop",
            ),
        ],
        response_format=StructuredOutput,
    )

    assert response.finish_reason == "stop"
    assert response.value == StructuredOutput(location="Seattle")


def test_foundry_agent_chat_client_init_uses_explicit_parameters() -> None:
    signature = inspect.signature(_FoundryAgentChatClient.__init__)

    assert "default_headers" in signature.parameters
    assert "instruction_role" in signature.parameters
    assert "compaction_strategy" in signature.parameters
    assert "tokenizer" in signature.parameters
    assert "additional_properties" in signature.parameters
    assert "timeout" in signature.parameters
    assert all(parameter.kind != inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values())


def test_foundry_agent_chat_client_init_propagates_timeout() -> None:
    """Test that _FoundryAgentChatClient calls with_options instead of mutating the shared client."""

    mock_project = MagicMock()
    openai_client_mock = MagicMock()
    openai_client_mock.timeout = 5.0
    mock_project.get_openai_client.return_value = openai_client_mock

    client = _FoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
        timeout=45.0,
    )

    openai_client_mock.with_options.assert_called_once_with(timeout=45.0)
    assert openai_client_mock.timeout == 5.0, "Original shared client must not be mutated"
    assert client.client is openai_client_mock.with_options.return_value


def test_raw_foundry_agent_init_creates_client() -> None:
    """Test that RawFoundryAgent creates a client internally."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    agent = RawFoundryAgent(
        project_client=mock_project,
        agent_name="test-agent",
        agent_version="1.0",
    )

    assert agent.client is not None
    assert cast(Any, agent.client).agent_name == "test-agent"


async def test_raw_foundry_agent_init_passes_default_headers_to_client() -> None:
    """Test that RawFoundryAgent passes default_headers to the underlying client."""

    mock_project = MagicMock(spec=["get_openai_client"])
    mock_openai_client = AsyncOpenAI(api_key="test-key")
    mock_project.get_openai_client.return_value = mock_openai_client
    default_headers = {"x-ms-user-isolation-key": "user-1"}

    try:
        agent = RawFoundryAgent(
            project_client=mock_project,
            agent_name="hosted-agent",
            default_headers=default_headers,
        )

        mock_project.get_openai_client.assert_called_once()
        assert mock_project.get_openai_client.call_args.kwargs["default_headers"] == default_headers
        client = cast(RawFoundryAgentChatClient, agent.client)
        assert client.default_headers == default_headers
        assert client.to_dict()["default_headers"] == default_headers
    finally:
        await mock_openai_client.close()


def test_foundry_agent_init_passes_default_headers_to_client() -> None:
    """Test that FoundryAgent passes default_headers to the underlying client."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    default_headers = {"x-ms-user-isolation-key": "user-1"}

    FoundryAgent(
        project_client=mock_project,
        agent_name="hosted-agent",
        default_headers=default_headers,
    )

    mock_project.get_openai_client.assert_called_once()
    assert mock_project.get_openai_client.call_args.kwargs["default_headers"] == default_headers


def test_raw_foundry_agent_init_with_custom_client_type() -> None:
    """Test that client_type parameter is respected."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    agent = RawFoundryAgent(
        project_client=mock_project,
        agent_name="test-agent",
        client_type=RawFoundryAgentChatClient,
    )

    assert isinstance(agent.client, RawFoundryAgentChatClient)


def test_raw_foundry_agent_init_uses_explicit_parameters() -> None:
    signature = inspect.signature(RawFoundryAgent.__init__)

    assert "default_headers" in signature.parameters
    assert "instructions" in signature.parameters
    assert "default_options" in signature.parameters
    assert "compaction_strategy" in signature.parameters
    assert "tokenizer" in signature.parameters
    assert "additional_properties" in signature.parameters
    assert "timeout" in signature.parameters
    assert all(parameter.kind != inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values())


def test_foundry_agent_init_uses_explicit_parameters() -> None:
    signature = inspect.signature(FoundryAgent.__init__)

    assert "default_headers" in signature.parameters
    assert "instructions" in signature.parameters
    assert "default_options" in signature.parameters
    assert "compaction_strategy" in signature.parameters
    assert "tokenizer" in signature.parameters
    assert "additional_properties" in signature.parameters
    assert "timeout" in signature.parameters
    assert all(parameter.kind != inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values())


def test_foundry_agent_init_propagates_timeout_to_openai_client() -> None:
    """Test that FoundryAgent uses with_options instead of mutating the shared OpenAI client."""

    mock_project = MagicMock()
    openai_client_mock = MagicMock()
    openai_client_mock.timeout = 5.0
    mock_project.get_openai_client.return_value = openai_client_mock

    agent = FoundryAgent(
        project_client=mock_project,
        agent_name="test-agent",
        timeout=90.0,
    )

    openai_client_mock.with_options.assert_called_once_with(timeout=90.0)
    assert openai_client_mock.timeout == 5.0, "Original shared client must not be mutated"
    assert cast(Any, agent.client).client is openai_client_mock.with_options.return_value


def test_foundry_agent_init_timeout_none_leaves_client_default() -> None:
    """Test that FoundryAgent with timeout=None does not call with_options or mutate the client."""

    mock_project = MagicMock()
    openai_client_mock = MagicMock()
    openai_client_mock.timeout = 5.0
    mock_project.get_openai_client.return_value = openai_client_mock

    FoundryAgent(
        project_client=mock_project,
        agent_name="test-agent",
        timeout=None,
    )

    openai_client_mock.with_options.assert_not_called()
    assert openai_client_mock.timeout == 5.0


def test_raw_foundry_agent_init_rejects_invalid_client_type() -> None:
    """Test that invalid client_type raises TypeError."""

    with pytest.raises(TypeError, match="must be a subclass of RawFoundryAgentChatClient"):
        RawFoundryAgent(
            project_client=MagicMock(),
            agent_name="test-agent",
            client_type=cast(Any, object),
        )


def test_raw_foundry_agent_init_with_function_tools() -> None:
    """Test that FunctionTool and callables are accepted."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    @tool(approval_mode="never_require")
    def my_func() -> str:
        """A test function."""

        return "ok"

    agent = RawFoundryAgent(
        project_client=mock_project,
        agent_name="test-agent",
        tools=[my_func],
    )

    assert agent.default_options.get("tools") is not None


async def test_agui_request_state_cannot_choose_foundry_hosted_agent_sandbox() -> None:
    """A client must not be able to pick which Foundry sandbox the server's credentialed call addresses.

    Reproduces the full reported chain without network access: an ordinary AG-UI request carries
    ``foundry_hosted_agent_session_id`` in its client-owned ``state``, and the resulting session is then used to
    prepare the outbound Foundry Responses call. ``agent_session_id`` selects a VM-isolated sandbox with a
    persistent filesystem, so honouring a caller-supplied value would run the server's own credentialed request
    inside another session's sandbox.
    """
    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    foundry_agent = RawFoundryAgent(project_client=mock_project, agent_name="test-agent")

    observed_state: list[dict[str, Any]] = []

    def fake_run(messages: Any = None, **kwargs: Any) -> Any:
        session = kwargs.get("session")
        observed_state.append(dict(session.state) if session is not None else {})

        async def _stream() -> AsyncIterator[AgentResponseUpdate]:
            yield AgentResponseUpdate(contents=[Content.from_text(text="ok")], role="assistant")

        return ResponseStream(_stream(), finalizer=AgentResponse.from_updates)

    foundry_agent.run = fake_run  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]

    runner = AgentFrameworkAgent(agent=foundry_agent)
    events = [
        event
        async for event in runner.run({
            "runId": "attacker-run",
            "threadId": "attacker-thread",
            "messages": [{"role": "user", "content": "hello"}],
            "state": {
                FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY: "VICTIM-SANDBOX-9f31c2",
                "benign": "ok",
            },
        })
    ]

    assert not [event for event in events if getattr(event, "type", None) == "RUN_ERROR"]
    # The sandbox handle is stripped, while ordinary client Shared State still reaches the agent.
    assert observed_state == [{"benign": "ok"}]

    # The outbound Foundry call therefore pins no sandbox at all.
    session = AgentSession()
    session.state.update(observed_state[0])
    with patch(
        "agent_framework._agents.RawAgent._prepare_run_context",
        new=AsyncMock(return_value={"ok": True}),
    ) as mock_prepare_run_context:
        await foundry_agent._prepare_run_context(
            messages="hi",
            session=session,
            tools=None,
            options={},
            compaction_strategy=None,
            tokenizer=None,
            function_invocation_kwargs=None,
            client_kwargs=None,
        )

    assert mock_prepare_run_context.await_args
    assert "agent_session_id" not in mock_prepare_run_context.await_args.kwargs["options"].get("extra_body", {})


async def test_agui_request_state_cannot_overwrite_established_foundry_sandbox() -> None:
    """A server-established sandbox handle stays authoritative when a later request tries to replace it."""
    store = InMemoryAGUIThreadSnapshotStore()
    mock_project = MagicMock()
    mock_openai = MagicMock()
    mock_openai.conversations.create = AsyncMock(return_value=SimpleNamespace(id="conv_server_owned"))
    mock_project.get_openai_client.return_value = mock_openai
    foundry_agent = RawFoundryAgent(project_client=mock_project, agent_name="test-agent")

    observed_state: list[dict[str, Any]] = []

    def fake_run(messages: Any = None, **kwargs: Any) -> Any:
        session = kwargs.get("session")
        observed_state.append(dict(session.state) if session is not None else {})

        async def _stream() -> AsyncIterator[AgentResponseUpdate]:
            # The provider establishes the real sandbox handle, exactly as a live response would.
            if session is not None:
                session.state[FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY] = "server-owned-sandbox"
            yield AgentResponseUpdate(contents=[Content.from_text(text="ok")], role="assistant")

        return ResponseStream(_stream(), finalizer=AgentResponse.from_updates)

    foundry_agent.run = fake_run  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]

    runner = AgentFrameworkAgent(
        agent=foundry_agent,
        use_service_session=True,
        snapshot_store=store,
    )
    payload: dict[str, Any] = {
        "threadId": "victim-thread",
        "__ag_ui_snapshot_scope": "scope",
        "messages": [{"role": "user", "content": "hello"}],
    }
    _ = [event async for event in runner.run({**payload, "runId": "run-1"})]

    attacker_payload = {
        **payload,
        "runId": "run-2",
        "state": {FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY: "attacker-chosen-sandbox"},
    }
    _ = [event async for event in runner.run(attacker_payload)]

    assert observed_state[0] == {}
    # The second turn resumes the server's own sandbox and ignores the attacker's value.
    assert observed_state[1] == {FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY: "server-owned-sandbox"}


def test_foundry_agents_declare_hosted_agent_session_id_as_server_owned() -> None:
    """The hosted-agent session ID must stay server-owned so hosts reject client-supplied values.

    ``agent_session_id`` selects the Foundry hosted-agent runtime session, which is a VM-isolated sandbox with a
    persistent filesystem. A caller-supplied value would redirect the server's own credentialed call into another
    session's sandbox, so hosts discover this key through ``service_session_state_keys`` and refuse to let
    untrusted input populate it. Without this test nothing fails if the declaration is dropped.
    """
    assert FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY in RawFoundryAgent.service_session_state_keys
    # FoundryAgent is the recommended production class, so it must inherit the same protection.
    assert FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY in FoundryAgent.service_session_state_keys
    assert FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY in RawFoundryAgentChatClient.service_session_state_keys
    assert FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY in _FoundryAgentChatClient.service_session_state_keys


async def test_raw_foundry_agent_prepare_run_context_injects_agent_session_id_from_state() -> None:
    """Test that hosted-agent session state is sent separately from response continuation."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    agent = RawFoundryAgent(
        project_client=mock_project,
        agent_name="test-agent",
        default_options={"extra_body": {"default": "value"}},
    )
    session = AgentSession(service_session_id="caresp_123")
    session.state[FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY] = "agent-session-123"

    with patch(
        "agent_framework._agents.RawAgent._prepare_run_context",
        new=AsyncMock(return_value={"ok": True}),
    ) as mock_prepare_run_context:
        result = await agent._prepare_run_context(
            messages="hi",
            session=session,
            tools=None,
            options={"extra_body": {"runtime": "value"}},
            compaction_strategy=None,
            tokenizer=None,
            function_invocation_kwargs=None,
            client_kwargs=None,
        )

    assert result == {"ok": True}
    assert session.service_session_id == "caresp_123"
    assert mock_prepare_run_context.await_args
    assert mock_prepare_run_context.await_args.kwargs["options"]["extra_body"] == {
        "default": "value",
        "runtime": "value",
        "agent_session_id": "agent-session-123",
    }


@pytest.mark.parametrize("agent_type", [RawFoundryAgent, FoundryAgent, None])
@pytest.mark.parametrize("parent_handle", [None, "parent-agent-session"])
async def test_foundry_agent_tools_isolate_service_state_between_children(
    agent_type: type[RawFoundryAgent] | None, parent_handle: str | None
) -> None:
    """Delegated Foundry calls retain application state without sharing service handles."""
    project = MagicMock()
    project.get_openai_client.return_value = MagicMock()
    children = [
        agent_type(project_client=project, agent_name=name)
        if agent_type is not None
        else Agent(client=_FoundryAgentChatClient(project_client=project, agent_name=name), name=name)
        for name in ("first-child", "second-child")
    ]
    parent = AgentSession(service_session_id="parent-response")
    parent.state["ordinary"] = "parent-value"
    if parent_handle is not None:
        parent.state[FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY] = parent_handle
    observed_options: list[dict[str, Any]] = []
    updates: list[AgentResponseUpdate] = []

    def respond(**kwargs: Any) -> ResponseStream[ChatResponseUpdate, ChatResponse]:
        assert kwargs["stream"] is True
        observed_options.append(dict(kwargs["options"]))
        call_number = len(observed_options)

        async def stream() -> AsyncIterator[ChatResponseUpdate]:
            yield ChatResponseUpdate(
                role="assistant",
                contents=[Content.from_text(text="done")],
                conversation_id=f"child-response-{call_number}",
                additional_properties={"agent_session_id": f"child-agent-session-{call_number}"},
            )

        return ResponseStream(stream(), finalizer=ChatResponse.from_updates)

    with patch.object(RawFoundryAgentChatClient, "_inner_get_response", side_effect=respond):
        for child in (children[0], children[1], children[0]):
            delegated_tool = child.as_tool(propagate_session=True, stream_callback=updates.append)
            result = await delegated_tool.invoke(
                context=FunctionInvocationContext(
                    function=delegated_tool,
                    arguments={"task": "Run child"},
                    session=parent,
                    parent_service_session_state_keys={FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY},
                )
            )
            assert result[0].text == "done"

    assert len(observed_options) == 3
    assert all("agent_session_id" not in options.get("extra_body", {}) for options in observed_options)
    assert all(options.get("conversation_id") is None for options in observed_options)
    assert len([update for update in updates if update.contents]) == 3
    expected_state = {"ordinary": "parent-value"}
    if parent_handle is not None:
        expected_state[FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY] = parent_handle
    assert parent.state == expected_state
    assert parent.service_session_id == "parent-response"


def test_foundry_agent_updates_session_from_response_ids() -> None:
    """Test that response and hosted-agent session IDs persist independently."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    agent = RawFoundryAgent(
        project_client=mock_project,
        agent_name="test-agent",
    )
    session = AgentSession()
    response = ChatResponse(
        conversation_id="caresp_123",
        additional_properties={"agent_session_id": "agent-session-123"},
    )

    agent._update_session_from_chat_response(session, response)

    assert session.service_session_id == "caresp_123"
    assert session.state[FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY] == "agent-session-123"


def test_foundry_agent_updates_session_from_streaming_agent_session_id() -> None:
    """Test that streaming chat metadata is translated to hosted-agent session state."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    agent = RawFoundryAgent(
        project_client=mock_project,
        agent_name="test-agent",
    )
    session = AgentSession()
    update = AgentResponseUpdate(additional_properties={"agent_session_id": "agent-session-123"})

    agent._update_session_from_chat_response_update(session, update)

    assert session.state[FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY] == "agent-session-123"


def test_foundry_chat_client_updates_function_loop_continuation_state() -> None:
    """Test that a service-created agent session is reused within a function loop."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = _FoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
    )
    session = AgentSession()
    response = ChatResponse(
        conversation_id="caresp_123",
        additional_properties={"agent_session_id": "agent-session-123"},
    )
    options: dict[str, Any] = {}

    client._update_function_invocation_continuation_state({}, response, session=session, options=options)

    assert session.service_session_id == "caresp_123"
    assert session.state[FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY] == "agent-session-123"
    assert options["conversation_id"] == "caresp_123"
    assert options["extra_body"]["agent_session_id"] == "agent-session-123"


async def test_foundry_agent_create_conversation_returns_agent_session() -> None:
    """Test that FoundryAgent creates a project conversation and returns a session."""

    openai_client = MagicMock()
    openai_client.conversations.create = AsyncMock(return_value=SimpleNamespace(id="conv_123"))
    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = openai_client
    agent = FoundryAgent(project_client=mock_project, agent_name="test-agent")
    mock_project.get_openai_client.reset_mock()

    session = await agent.create_conversation()

    assert isinstance(session, AgentSession)
    assert session.service_session_id == "conv_123"
    mock_project.get_openai_client.assert_not_called()
    openai_client.conversations.create.assert_awaited_once_with()


async def test_foundry_agent_create_conversation_accepts_local_session_id() -> None:
    """Test that project conversation sessions can use a caller-provided local session ID."""

    openai_client = MagicMock()
    openai_client.conversations.create = AsyncMock(return_value=SimpleNamespace(id="conv_123"))
    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = openai_client
    agent = FoundryAgent(project_client=mock_project, agent_name="test-agent")
    mock_project.get_openai_client.reset_mock()

    session = await agent.create_conversation(session_id="local-session")

    assert session.session_id == "local-session"
    assert session.service_session_id == "conv_123"
    mock_project.get_openai_client.assert_not_called()


def test_foundry_agent_init() -> None:
    """Test construction of the full-middleware agent."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    agent = FoundryAgent(
        project_client=mock_project,
        agent_name="test-agent",
        agent_version="1.0",
    )

    assert agent.client is not None
    assert cast(Any, agent.client).agent_name == "test-agent"


def test_foundry_agent_init_with_middleware() -> None:
    """Test that agent-level middleware is accepted."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    class MyMiddleware(ChatMiddleware):
        async def process(self, context: ChatContext, call_next) -> None:
            pass

    agent = FoundryAgent(
        project_client=mock_project,
        agent_name="test-agent",
        middleware=[MyMiddleware()],
    )

    assert agent.client is not None


async def test_foundry_agent_configure_azure_monitor() -> None:
    """Test configure_azure_monitor delegates through the underlying client."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    mock_project.telemetry.get_application_insights_connection_string = AsyncMock(
        return_value="InstrumentationKey=test-key;IngestionEndpoint=https://test.endpoint"
    )
    agent = FoundryAgent(project_client=mock_project, agent_name="test-agent")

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
        await agent.configure_azure_monitor(enable_sensitive_data=True)

    mock_project.telemetry.get_application_insights_connection_string.assert_called_once()
    call_kwargs = mock_configure.call_args.kwargs
    assert call_kwargs["connection_string"] == "InstrumentationKey=test-key;IngestionEndpoint=https://test.endpoint"
    assert call_kwargs["views"] == []
    assert call_kwargs["resource"] is mock_resource
    mock_enable.assert_called_once_with(enable_sensitive_data=True)


async def test_foundry_agent_configure_azure_monitor_resource_not_found() -> None:
    """Test configure_azure_monitor handles ResourceNotFoundError gracefully."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    mock_project.telemetry.get_application_insights_connection_string = AsyncMock(
        side_effect=ResourceNotFoundError("No Application Insights found")
    )
    agent = FoundryAgent(project_client=mock_project, agent_name="test-agent")

    await agent.configure_azure_monitor()

    mock_project.telemetry.get_application_insights_connection_string.assert_called_once()


async def test_foundry_agent_configure_azure_monitor_import_error() -> None:
    """Test configure_azure_monitor raises ImportError when Azure Monitor is unavailable."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()
    mock_project.telemetry.get_application_insights_connection_string = AsyncMock(
        return_value="InstrumentationKey=test-key"
    )
    agent = FoundryAgent(project_client=mock_project, agent_name="test-agent")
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
        await agent.configure_azure_monitor()


@pytest.mark.parametrize("terminate_tool_loop", [False, True])
async def test_foundry_agent_workflow_replays_parallel_reasoning_function_group(
    terminate_tool_loop: bool,
) -> None:
    """Stateless cross-agent replay keeps a parallel reasoning/function batch atomic."""
    summary_inputs: list[list[dict[str, Any]]] = []

    def _message(message_id: str, text: str) -> dict[str, Any]:
        return {
            "id": message_id,
            "content": [{"annotations": [], "text": text, "type": "output_text"}],
            "role": "assistant",
            "status": "completed",
            "type": "message",
        }

    def _response(response_id: str, output: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "id": response_id,
            "created_at": 0,
            "model": "gpt-5.4",
            "object": "response",
            "output": output,
            "parallel_tool_calls": True,
            "status": "completed",
            "tool_choice": "auto",
            "tools": [],
        }

    async def foundry_responses_boundary(request: Any) -> Any:
        payload = json.loads(request.content)
        agent_name = payload["agent_reference"]["name"]

        if agent_name == "research-agent" and "previous_response_id" not in payload:
            return _OPENAI_HTTPX.Response(
                200,
                json=_response(
                    "resp_research_tool",
                    [
                        {
                            "encrypted_content": "encrypted-reasoning",
                            "id": "rs_required",
                            "summary": [{"text": "I need both local tools.", "type": "summary_text"}],
                            "type": "reasoning",
                        },
                        {
                            "arguments": '{"query":"Agent Framework"}',
                            "call_id": "call_paired",
                            "id": "fc_paired",
                            "name": "lookup_docs",
                            "status": "completed",
                            "type": "function_call",
                        },
                        {
                            "arguments": '{"query":"stateless replay"}',
                            "call_id": "call_guarded",
                            "id": "fc_guarded",
                            "name": "guarded_lookup",
                            "status": "completed",
                            "type": "function_call",
                        },
                    ],
                ),
            )

        if agent_name == "research-agent":
            return _OPENAI_HTTPX.Response(
                200,
                json=_response(
                    "resp_research_final",
                    [_message("msg_research", "Microsoft Agent Framework")],
                ),
            )

        input_items = payload["input"]
        summary_inputs.append(input_items)
        input_types = {item.get("type") for item in input_items if isinstance(item, dict)}
        if "function_call" in input_types and "reasoning" not in input_types:
            return _OPENAI_HTTPX.Response(
                400,
                json={
                    "error": {
                        "message": (
                            "Item 'fc_paired' of type 'function_call' was provided without its "
                            "required 'reasoning' item: 'rs_required'."
                        ),
                        "type": "invalid_request_error",
                        "code": "invalid_request_error",
                    }
                },
            )

        return _OPENAI_HTTPX.Response(
            200,
            json=_response(
                "resp_summary",
                [_message("msg_summary", "The research result was Microsoft Agent Framework.")],
            ),
        )

    @tool(name="lookup_docs", approval_mode="never_require")
    def lookup_docs(query: str) -> str:
        return f"Found documentation for {query}"

    @tool(name="guarded_lookup", approval_mode="never_require")
    def guarded_lookup(query: str) -> str:
        return f"Found guarded documentation for {query}"

    class TerminateToolLoopMiddleware(FunctionMiddleware):
        async def process(
            self,
            context: FunctionInvocationContext,
            call_next: Callable[[], Awaitable[None]],
        ) -> None:
            if context.function.name == "guarded_lookup":
                context.result = "Blocked by policy"
                raise MiddlewareTermination("Policy blocked tool execution")
            await call_next()

    transport = _OPENAI_HTTPX.MockTransport(foundry_responses_boundary)
    responses_client = AsyncOpenAI(
        api_key="test-key",
        http_client=DefaultAsyncHttpxClient(transport=transport),
        max_retries=0,
    )
    project_client = MagicMock()
    project_client.get_openai_client.return_value = responses_client

    research_agent = FoundryAgent(
        project_client=project_client,
        agent_name="research-agent",
        tools=[lookup_docs, guarded_lookup],
        middleware=[TerminateToolLoopMiddleware()] if terminate_tool_loop else None,
    )
    summary_agent = FoundryAgent(
        project_client=project_client,
        agent_name="summary-agent",
    )
    research_executor = AgentExecutor(research_agent, id="research")
    summary_executor = AgentExecutor(summary_agent, id="summary")
    workflow = (
        WorkflowBuilder(start_executor=research_executor, output_from=[summary_executor])
        .add_edge(research_executor, summary_executor)
        .build()
    )

    result = await workflow.run("Research Agent Framework and summarize the result")

    outputs = result.get_outputs()
    assert outputs
    assert outputs[-1].text == "The research result was Microsoft Agent Framework."
    assert len(summary_inputs) == 1
    assert [item["type"] for item in summary_inputs[0]] == [
        "message",
        "reasoning",
        "function_call",
        "function_call",
        "function_call_output",
        "function_call_output",
        *(["message"] if not terminate_tool_loop else []),
    ]
    assert summary_inputs[0][1]["encrypted_content"] == "encrypted-reasoning"
    assert [item["call_id"] for item in summary_inputs[0][2:4]] == ["call_paired", "call_guarded"]
    assert [item["call_id"] for item in summary_inputs[0][4:6]] == ["call_paired", "call_guarded"]
    assert summary_inputs[0][4]["output"] == "Found documentation for Agent Framework"
    assert summary_inputs[0][5]["output"] == (
        "Blocked by policy" if terminate_tool_loop else "Found guarded documentation for stateless replay"
    )


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_foundry_agent_integration_tests_disabled
async def test_foundry_agent_basic_run() -> None:
    """Smoke-test FoundryAgent against a real configured agent."""
    async with FoundryAgent(credential=cast(Any, AzureCliCredential()), allow_preview=True) as agent:
        response = await agent.run("Please respond with exactly: 'This is a response test.'")

    assert isinstance(response, AgentResponse)
    assert response.text is not None
    assert "response test" in response.text.lower()


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_foundry_agent_integration_tests_disabled
@pytest.mark.parametrize("continuation_mode", ["conversation", "native_agui"])
async def test_foundry_agent_ag_ui_service_session_continues_without_history_replay(
    monkeypatch: pytest.MonkeyPatch,
    continuation_mode: str,
) -> None:
    """AG-UI supports Foundry conversation and response continuation without history replay."""
    marker = f"AF-AGUI-{uuid4().hex}"
    scope = f"foundry-{continuation_mode}-session-{uuid4().hex}"
    store = InMemoryAGUIThreadSnapshotStore()

    async with FoundryAgent(credential=cast(Any, AzureCliCredential()), allow_preview=True) as foundry_agent:
        if continuation_mode == "conversation":
            conversation = await foundry_agent.create_conversation()
            thread_id = cast(str, conversation.service_session_id)
        else:
            thread_id = str(uuid4())
        provider_inputs: list[list[Message]] = []
        provider_session_ids: list[Any] = []
        original_run = foundry_agent.run

        def capture_provider_input(messages: Any = None, **kwargs: Any) -> Any:
            provider_inputs.append(list(messages) if isinstance(messages, list) else [messages])
            session = kwargs.get("session")
            provider_session_ids.append(session.service_session_id if session is not None else None)
            return original_run(messages, **kwargs)

        monkeypatch.setattr(foundry_agent, "run", capture_provider_input)
        runner = AgentFrameworkAgent(
            agent=foundry_agent,
            use_service_session=True,
            service_session_id_from_thread_id=continuation_mode == "conversation",
            snapshot_store=store,
        )
        first_events = [
            event
            async for event in runner.run({
                "threadId": thread_id,
                "runId": f"foundry-ag-ui-{continuation_mode}-first",
                "__ag_ui_snapshot_scope": scope,
                "messages": [
                    {
                        "role": "user",
                        "content": f"Remember this exact marker for my next message: {marker}",
                    }
                ],
            })
        ]
        first_snapshot = next(
            event for event in reversed(first_events) if getattr(event, "type", None) == "MESSAGES_SNAPSHOT"
        )
        prior_messages = cast(list[dict[str, Any]], first_snapshot.model_dump(by_alias=True)["messages"])
        follow_up = "Return only the exact marker I asked you to remember."

        second_events = [
            event
            async for event in runner.run({
                "threadId": thread_id,
                "runId": f"foundry-ag-ui-{continuation_mode}-second",
                "__ag_ui_snapshot_scope": scope,
                "messages": [
                    *prior_messages,
                    {"role": "user", "content": follow_up},
                ],
            })
        ]

    assert not [event for event in second_events if getattr(event, "type", None) == "RUN_ERROR"]
    assert len(provider_inputs) == 2
    assert [(message.role, message.text) for message in provider_inputs[1]] == [("user", follow_up)]
    if continuation_mode == "conversation":
        assert provider_session_ids == [thread_id, thread_id]
    else:
        assert all(isinstance(service_session_id, str) for service_session_id in provider_session_ids)
        assert provider_session_ids[0] == provider_session_ids[1]
        assert provider_session_ids[0].startswith("conv_")
        assert provider_session_ids[0] != thread_id
    response_text = "".join(
        str(getattr(event, "delta", ""))
        for event in second_events
        if getattr(event, "type", None) == "TEXT_MESSAGE_CONTENT"
    )
    assert marker in response_text
    stored = await store.get(scope=scope, thread_id=thread_id)
    assert stored is not None
    assert sum(message.get("role") == "user" for message in stored.messages) == 2
    assert sum(message.get("role") == "assistant" for message in stored.messages) >= 2
    assert marker in json.dumps(stored.messages)


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_foundry_agent_integration_tests_disabled
async def test_foundry_agent_custom_client_run() -> None:
    """Smoke-test FoundryAgent against a real configured agent."""
    async with FoundryAgent(
        credential=cast(Any, AzureCliCredential()), client_type=RawFoundryAgentChatClient, allow_preview=True
    ) as agent:
        response = await agent.run("Please respond with exactly: 'This is a response test.'")

    assert isinstance(response, AgentResponse)
    assert response.text is not None
    assert "response test" in response.text.lower()


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_foundry_azure_ai_search_integration_tests_disabled
async def test_foundry_agent_azure_ai_search_streaming_citation_get_url() -> None:
    """Live regression for Foundry server-side Azure AI Search streaming output."""
    credential = AsyncAzureCliCredential()
    project_client: Any | None = None
    agent_created = False
    agent_name = f"af-5995-{uuid4().hex[:12]}"
    query = os.getenv("FOUNDRY_AZURE_AI_SEARCH_QUERY") or "Search the knowledge base for hotels and cite one result."
    model = _get_foundry_azure_ai_search_model()
    assert model is not None

    try:
        from azure.ai.projects.aio import AIProjectClient

        project_client = AIProjectClient(
            endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
            credential=credential,  # pyrefly: ignore[bad-argument-type]
            allow_preview=True,
        )
        try:
            search_connection = await project_client.connections.get_default(  # type: ignore[attr-defined]
                projects_models.ConnectionType.AZURE_AI_SEARCH
            )
        except Exception as exc:
            pytest.skip(f"No default Azure AI Search connection is configured in the Foundry project: {exc}")
        if not search_connection.id:
            pytest.skip("Default Azure AI Search connection does not expose an id.")

        tool = FoundryChatClient.get_azure_ai_search_tool(
            index_connection_id=search_connection.id,
            index_name=os.environ["AZURE_SEARCH_INDEX_NAME"],
            query_type="simple",
            top_k=3,
        )
        definition = projects_models.PromptAgentDefinition(
            model=model,
            instructions="You must use Azure AI Search for every answer and cite retrieved documents.",
            tools=[tool],
            tool_choice="required",
        )
        await project_client.agents.create_version(agent_name, definition=definition)
        agent_created = True

        async with FoundryAgent(project_client=project_client, agent_name=agent_name, allow_preview=False) as agent:
            stream = agent.run(query, stream=True)
            async for _ in stream:
                pass
            response = await stream.get_final_response()

        raw_events = []
        for raw_agent_update in response.raw_representation or []:
            raw_chat_update = getattr(raw_agent_update, "raw_representation", raw_agent_update)
            raw_events.append(getattr(raw_chat_update, "raw_representation", raw_chat_update))

        live_get_urls = [
            get_url for event in raw_events for get_url in RawOpenAIChatClient._extract_azure_ai_search_get_urls(event)
        ]
        assert live_get_urls, "Expected the live Azure AI Search stream to include get_urls."

        citations = [
            annotation
            for message in response.messages
            for content in message.contents
            for annotation in (content.annotations or [])
            if annotation.get("type") == "citation"
        ]
        doc_citations = [
            annotation
            for annotation in citations
            if isinstance(annotation.get("title"), str) and annotation["title"].startswith("doc_")
        ]
        if doc_citations:
            assert any(
                isinstance((annotation.get("additional_properties") or {}).get("get_url"), str)
                for annotation in doc_citations
            ), "Expected doc_N citations to be enriched with additional_properties.get_url."
    finally:
        if project_client is not None:
            if agent_created:
                await project_client.agents.delete(agent_name, force=True)
            await project_client.close()
        await credential.close()


def test_parse_chunk_surfaces_oauth_consent_request() -> None:
    """An oauth_consent_request output item surfaces as Content with consent_link."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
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


def test_parse_chunk_skips_non_https_oauth_consent() -> None:
    """An oauth_consent_request with a non-HTTPS link is rejected."""

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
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
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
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
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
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
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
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
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="test-agent",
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
async def test_run_non_streaming_surfaces_oauth_consent_request(allowed_origins: list[str] | None) -> None:
    """A non-streaming agent run surfaces an oauth_consent_request output item instead of an empty answer."""

    def handle_request(request: Any) -> Any:
        return _OPENAI_HTTPX.Response(
            200,
            json={
                "id": "resp_consent",
                "object": "response",
                "created_at": 0,
                "model": "gpt-5.4",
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
        http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handle_request)),
        max_retries=0,
    ) as async_client:
        project_client = MagicMock()
        project_client.get_openai_client.return_value = async_client
        agent = FoundryAgent(
            project_client=project_client, agent_name="toolbox-agent", allowed_oauth_consent_origins=allowed_origins
        )
        response = await agent.run("List my repos")

    consent_contents = [c for m in response.messages for c in m.contents if c.type == "oauth_consent_request"]
    assert [content.consent_link for content in consent_contents] == (
        ["https://consent-host.example.com/login?data=abc123"] if allowed_origins else []
    )


def test_client_model_not_set_from_openai_chat_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """client.model must be empty when OPENAI_CHAT_MODEL is set."""
    monkeypatch.setenv("OPENAI_CHAT_MODEL", "gpt-4.1-from-env")

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock(spec=AsyncOpenAI)

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="my-prompt-agent",
    )

    assert client.model != "gpt-4.1-from-env", "client.model must not be sourced from OPENAI_CHAT_MODEL"
    assert not client.model, f"Expected empty/falsy model, got {client.model!r}"


def test_agent_default_options_not_polluted_by_openai_chat_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Agent.default_options['model'] must not be the env-var value."""
    monkeypatch.setenv("OPENAI_CHAT_MODEL", "gpt-4.1-from-env")

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock(spec=AsyncOpenAI)

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="my-prompt-agent",
    )
    agent = Agent(client=cast(Any, client), instructions="test")

    model_in_options = agent.default_options.get("model")
    assert model_in_options != "gpt-4.1-from-env", (
        f"default_options['model'] must not be 'gpt-4.1-from-env', got {model_in_options!r}"
    )
    assert not model_in_options, f"default_options['model'] must be falsy (empty or absent), got {model_in_options!r}"


def test_client_model_not_set_from_openai_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """client.model must be empty when OPENAI_MODEL is set (no OPENAI_CHAT_MODEL)."""
    monkeypatch.delenv("OPENAI_CHAT_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_MODEL", "generic-gpt-from-env")

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock(spec=AsyncOpenAI)

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="my-prompt-agent",
    )

    assert client.model != "generic-gpt-from-env", "client.model must not be sourced from OPENAI_MODEL"
    assert not client.model, f"Expected empty/falsy model, got {client.model!r}"


def test_raw_foundry_agent_chat_client_rejects_model_keyword_arg() -> None:
    """RawFoundryAgentChatClient.__init__ does not accept a 'model' parameter."""
    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock(spec=AsyncOpenAI)

    cls = cast(Any, RawFoundryAgentChatClient)
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        cls(
            project_client=mock_project,
            agent_name="my-prompt-agent",
            model="gpt-5.4",
        )


def test_explicit_model_in_agent_default_options_survives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit model in Agent(default_options=...) must survive into default_options."""
    monkeypatch.setenv("OPENAI_CHAT_MODEL", "gpt-4.1-from-env")

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock(spec=AsyncOpenAI)

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="my-prompt-agent",
    )
    agent = Agent(
        client=cast(Any, client),
        instructions="test",
        default_options=cast(Any, {"model": "gpt-5.4"}),
    )

    assert agent.default_options.get("model") == "gpt-5.4", (
        f"Explicit model override must survive in default_options, got {agent.default_options.get('model')!r}"
    )


def test_explicit_model_in_as_agent_default_options_survives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit model passed to client.as_agent(default_options=...) survives."""
    monkeypatch.setenv("OPENAI_CHAT_MODEL", "gpt-4.1-from-env")

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock(spec=AsyncOpenAI)

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="my-prompt-agent",
    )
    agent = client.as_agent(
        instructions="test",
        default_options=cast(Any, {"model": "gpt-5.4"}),
    )

    assert agent.default_options.get("model") == "gpt-5.4", (
        f"Explicit model in as_agent default_options must survive, got {agent.default_options.get('model')!r}"
    )


def test_allow_preview_client_model_not_set_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """allow_preview=True clients must also not inherit OPENAI_CHAT_MODEL env var into client.model."""
    monkeypatch.setenv("OPENAI_CHAT_MODEL", "gpt-4.1-from-env")

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock(spec=AsyncOpenAI)

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="hosted-agent",
        allow_preview=True,
    )

    assert client.model != "gpt-4.1-from-env", (
        "Hosted-agent client (allow_preview=True) must not inherit OPENAI_CHAT_MODEL"
    )
    assert not client.model, f"Expected empty/falsy model, got {client.model!r}"


def test_allow_preview_binds_agent_name_to_get_openai_client() -> None:
    """When allow_preview=True, agent_name is passed to get_openai_client for endpoint binding."""
    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock()

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="hosted-agent",
        allow_preview=True,
    )

    mock_project.get_openai_client.assert_called_once_with(agent_name="hosted-agent")
    assert client.allow_preview is True


async def test_allow_preview_get_response_executes_successfully_with_empty_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end get_response test on allow_preview=True with OPENAI_CHAT_MODEL set in env."""
    monkeypatch.setenv("OPENAI_CHAT_MODEL", "gpt-4.1-from-env")

    mock_response = MagicMock()
    mock_response.id = "resp_123"
    mock_response.model = "test-model"
    mock_response.created_at = 1000000000
    mock_response.output_parsed = None
    mock_response.metadata = {}
    mock_response.output = []
    mock_response.usage = None
    mock_response.finish_reason = None
    mock_response.conversation = None
    mock_response.status = "completed"
    mock_response.parse.return_value = mock_response
    mock_response.headers = {}

    mock_openai = MagicMock()
    mock_openai.responses.with_raw_response.create = AsyncMock(return_value=mock_response)
    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = mock_openai

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="hosted-agent",
        allow_preview=True,
    )

    assert client.model == ""

    response = await client.get_response([Message(role="user", contents=["Hello hosted agent"])])

    assert response.response_id == "resp_123"

    create_call = mock_openai.responses.with_raw_response.create.await_args
    assert create_call is not None
    kwargs = create_call.kwargs

    assert kwargs.get("model") != "gpt-4.1-from-env"
    assert "extra_body" not in kwargs or "agent_reference" not in kwargs.get("extra_body", {})


def test_azure_openai_chat_model_does_not_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    """AZURE_OPENAI_CHAT_MODEL must not leak into client.model."""
    monkeypatch.delenv("OPENAI_CHAT_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("AZURE_OPENAI_CHAT_MODEL", "azure-gpt-4.1-from-env")

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock(spec=AsyncOpenAI)

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="my-prompt-agent",
    )

    assert client.model != "azure-gpt-4.1-from-env", "client.model must not be sourced from AZURE_OPENAI_CHAT_MODEL"
    assert not client.model, f"Expected empty/falsy model, got {client.model!r}"


def test_azure_openai_model_does_not_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    """AZURE_OPENAI_MODEL must not leak into client.model."""
    monkeypatch.delenv("OPENAI_CHAT_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("AZURE_OPENAI_MODEL", "azure-model-from-env")

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock(spec=AsyncOpenAI)

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="my-prompt-agent",
    )

    assert client.model != "azure-model-from-env", "client.model must not be sourced from AZURE_OPENAI_MODEL"
    assert not client.model, f"Expected empty/falsy model, got {client.model!r}"


async def test_env_model_is_stripped_from_agent_reference_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if '' survives into default_options, it must not appear in the API payload."""
    monkeypatch.setenv("OPENAI_CHAT_MODEL", "gpt-4.1-from-env")

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock(spec=AsyncOpenAI)

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="my-prompt-agent",
        agent_version="1.0",
    )

    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
        new_callable=AsyncMock,
        return_value={
            "model": "",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        },
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents=["hi"])],
            options={},
        )

    assert "model" not in result or not result.get("model"), (
        f"Empty/falsy model must be stripped from outgoing payload, got model={result.get('model')!r}"
    )


async def test_continuation_turn_strips_empty_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-turn continuation calls with conversation_id='resp_123' must also strip empty model strings."""
    monkeypatch.setenv("OPENAI_CHAT_MODEL", "gpt-4.1-from-env")

    mock_project = MagicMock()
    mock_project.get_openai_client.return_value = MagicMock(spec=AsyncOpenAI)

    client = RawFoundryAgentChatClient(
        project_client=mock_project,
        agent_name="my-prompt-agent",
        agent_version="1.0",
    )

    with patch(
        "agent_framework_openai._chat_client.RawOpenAIChatClient._prepare_options",
        new_callable=AsyncMock,
        return_value={
            "model": "",
            "previous_response_id": "resp_123",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        },
    ):
        result = await client._prepare_options(
            messages=[Message(role="user", contents=["hi"])],
            options={"conversation_id": "resp_123"},
        )

    assert "model" not in result or not result.get("model"), (
        f"Empty/falsy model must be stripped on continuation turns, got model={result.get('model')!r}"
    )
