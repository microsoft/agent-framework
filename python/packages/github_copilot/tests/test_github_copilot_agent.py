# Copyright (c) Microsoft. All rights reserved.

import asyncio
import base64
import inspect
import json
import logging
import os
import unittest.mock
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from agent_framework import (
    Agent,
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    BaseAgent,
    BaseChatClient,
    ChatOptions,
    Content,
    ContextProvider,
    FunctionInvocationContext,
    FunctionTool,
    HistoryProvider,
    MCPStdioTool,
    Message,
    ResponseStream,
    ToolApprovalMiddleware,
    tool,
)
from agent_framework.exceptions import AgentException, MiddlewareException
from copilot.session import PermissionHandler, PermissionInvocation, PreToolUseHookInput
from copilot.session_events import (
    AssistantUsageData,
    Data,
    PermissionRequestShell,
    PermissionRequestShellCommand,
    PermissionRequestWrite,
    SessionEvent,
    SessionEventType,
    ToolExecutionCompleteError,
    ToolExecutionCompleteResult,
)
from copilot.tools import ToolInvocation, ToolResult
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent_framework_github_copilot import GitHubCopilotAgent, GitHubCopilotOptions, RawGitHubCopilotAgent
from agent_framework_github_copilot._feature_usage import FeatureIndex

SUPPORTED_CLI_VERSION = "1.0.106"


def copilot_options(options: GitHubCopilotOptions) -> GitHubCopilotOptions:
    """Return GitHub Copilot options with concrete TypedDict typing for tests."""
    return options


def pre_tool_use_input(tool_name: str) -> PreToolUseHookInput:
    """Build a complete PreToolUseHookInput for exercising on_pre_tool_use hooks in tests."""
    return {
        "sessionId": "test-session",
        "timestamp": datetime.now(timezone.utc),
        "workingDirectory": ".",
        "toolName": tool_name,
        "toolArgs": {},
        "agentId": "test-agent",
        "agentType": "test",
        "parentAgentId": "test-parent",
    }


def shell_request(
    command_identifiers: Sequence[str], can_offer_session_approval: bool = True
) -> PermissionRequestShell:
    """Build a shell permission request covering the given command identifiers."""
    return PermissionRequestShell(
        can_offer_session_approval=can_offer_session_approval,
        commands=[
            PermissionRequestShellCommand(identifier=identifier, read_only=True) for identifier in command_identifiers
        ],
        full_command_text=" && ".join(command_identifiers),
        has_write_file_redirection=False,
        intention="run commands",
        possible_paths=[],
        possible_urls=[],
    )


def write_request(can_offer_session_approval: bool = True) -> PermissionRequestWrite:
    """Build a write permission request."""
    return PermissionRequestWrite(
        can_offer_session_approval=can_offer_session_approval,
        diff="+ hello",
        file_name="a.txt",
        intention="write a file",
        new_file_contents="hello",
    )


def create_session_event(
    event_type: SessionEventType,
    content: str | None = None,
    delta_content: str | None = None,
    message_id: str | None = None,
    error_message: str | None = None,
) -> SessionEvent:
    """Create a mock session event for testing."""
    data = Data(
        content=content,
        delta_content=delta_content,
        message_id=message_id or str(uuid4()),
        message=error_message,
    )
    return SessionEvent(
        data=data,
        id=uuid4(),
        timestamp=datetime.now(timezone.utc),
        type=event_type,
    )


@pytest.fixture
def mock_session() -> MagicMock:
    """Create a mock CopilotSession."""
    session = MagicMock()
    session.session_id = "test-session-id"
    # No request ID, like a legacy runtime, so streaming accepts every event. Tests of request
    # correlation set a request ID and emit the matching user message event.
    session.send = AsyncMock(return_value=None)
    session.send_and_wait = AsyncMock()
    session.destroy = AsyncMock()
    session.on = MagicMock(return_value=lambda: None)
    return session


@pytest.fixture
def mock_client(mock_session: MagicMock) -> MagicMock:
    """Create a mock CopilotClient.

    ``create_session`` / ``resume_session`` validate their call arguments against the
    real SDK signatures, so that agent-internal or otherwise invalid keyword arguments
    (which a permissive mock would silently accept) surface as ``TypeError`` here just
    as they would against the real client.
    """
    from copilot import CopilotClient

    def _validating(method_name: str) -> "AsyncMock":
        real = getattr(CopilotClient, method_name)
        sig = inspect.signature(real)
        params = list(sig.parameters.values())
        if params and params[0].name == "self":
            sig = sig.replace(parameters=params[1:])

        def _side_effect(*args: Any, **kwargs: Any) -> MagicMock:
            # Raises TypeError if args/kwargs are not valid for the real signature.
            sig.bind(*args, **kwargs)
            return mock_session

        return AsyncMock(side_effect=_side_effect)

    client = MagicMock()
    client.start = AsyncMock()
    client.get_status = AsyncMock(return_value=MagicMock(version=SUPPORTED_CLI_VERSION))
    client.stop = AsyncMock(return_value=[])
    client.create_session = _validating("create_session")
    client.resume_session = _validating("resume_session")
    return client


@pytest.fixture
def assistant_message_event() -> SessionEvent:
    """Create a mock assistant message event."""
    return create_session_event(
        SessionEventType.ASSISTANT_MESSAGE,
        content="Test response",
        message_id="test-msg-id",
    )


@pytest.fixture
def assistant_delta_event() -> SessionEvent:
    """Create a mock assistant message delta event."""
    return create_session_event(
        SessionEventType.ASSISTANT_MESSAGE_DELTA,
        delta_content="Hello",
        message_id="test-msg-id",
    )


@pytest.fixture
def session_idle_event() -> SessionEvent:
    """Create a mock session idle event."""
    return create_session_event(SessionEventType.SESSION_IDLE)


@pytest.fixture
def session_error_event() -> SessionEvent:
    """Create a mock session error event."""
    return create_session_event(
        SessionEventType.SESSION_ERROR,
        error_message="Test error",
    )


class TestGitHubCopilotAgentInit:
    """Test cases for GitHubCopilotAgent initialization."""

    def test_init_with_client(self, mock_client: MagicMock) -> None:
        """Test initialization with pre-configured client."""
        agent = GitHubCopilotAgent(client=mock_client)
        assert agent._client == mock_client  # type: ignore
        assert agent._owns_client is False  # type: ignore
        assert agent.id is not None

    def test_init_without_client(self) -> None:
        """Test initialization without client creates settings."""
        agent = GitHubCopilotAgent()
        assert agent._client is None  # type: ignore
        assert agent._owns_client is True  # type: ignore
        assert agent._settings is not None  # type: ignore

    def test_init_with_default_options(self) -> None:
        """Test initialization with default_options parameter."""
        agent = GitHubCopilotAgent(default_options=copilot_options({"model": "claude-sonnet-4", "timeout": 120}))
        assert agent._settings["model"] == "claude-sonnet-4"  # type: ignore
        assert agent._settings["timeout"] == 120  # type: ignore

    def test_init_with_tools(self) -> None:
        """Test initialization with function tools."""

        def my_tool(arg: str) -> str:
            return f"Result: {arg}"

        agent = GitHubCopilotAgent(tools=[my_tool])
        assert len(agent._tools) == 1  # type: ignore

    def test_init_with_instructions_parameter(self) -> None:
        """Test initialization with instructions parameter."""
        agent = GitHubCopilotAgent(instructions="You are a helpful assistant.")
        assert agent._default_options.get("system_message") == {  # type: ignore
            "mode": "append",
            "content": "You are a helpful assistant.",
        }

    def test_init_with_system_message_in_default_options(self) -> None:
        """Test initialization with system_message object in default_options."""
        agent = GitHubCopilotAgent(
            default_options=copilot_options({
                "system_message": {"mode": "append", "content": "You are a helpful assistant."}
            })
        )
        assert agent._default_options.get("system_message") == {  # type: ignore
            "mode": "append",
            "content": "You are a helpful assistant.",
        }

    def test_init_with_system_message_replace_mode(self) -> None:
        """Test initialization with system_message in replace mode."""
        agent = GitHubCopilotAgent(
            default_options=copilot_options({"system_message": {"mode": "replace", "content": "Custom system prompt."}})
        )
        assert agent._default_options.get("system_message") == {  # type: ignore
            "mode": "replace",
            "content": "Custom system prompt.",
        }

    def test_instructions_parameter_takes_precedence_for_content(self) -> None:
        """Test that direct instructions parameter takes precedence for content but preserves mode."""
        agent = GitHubCopilotAgent(
            instructions="Direct instructions",
            default_options=copilot_options({
                "system_message": {"mode": "replace", "content": "Options system_message"}
            }),
        )
        assert agent._default_options.get("system_message") == {  # type: ignore
            "mode": "replace",
            "content": "Direct instructions",
        }

    def test_instructions_parameter_defaults_to_append_mode(self) -> None:
        """Test that instructions parameter defaults to append mode when no system_message provided."""
        agent = GitHubCopilotAgent(instructions="Direct instructions")
        assert agent._default_options.get("system_message") == {  # type: ignore
            "mode": "append",
            "content": "Direct instructions",
        }

    def test_default_options_includes_model_for_telemetry(self) -> None:
        """Test that default_options merges model from settings for AgentTelemetryLayer span attributes."""
        agent = GitHubCopilotAgent(default_options=copilot_options({"model": "claude-sonnet-4-5", "timeout": 120}))
        opts = agent.default_options
        assert opts["model"] == "claude-sonnet-4-5"
        assert "timeout" not in opts  # timeout is extracted into _settings, not returned in default_options

    def test_default_options_without_model_configured(self) -> None:
        """Test that default_options works correctly when no model is configured."""
        agent = GitHubCopilotAgent(instructions="Helper")
        opts = agent.default_options
        assert "model" not in opts
        assert opts.get("system_message") == {"mode": "append", "content": "Helper"}

    def test_default_options_returns_independent_copy(self) -> None:
        """Test that mutating the returned dict does not affect internal state."""
        agent = GitHubCopilotAgent(default_options=copilot_options({"model": "gpt-5.1-mini"}))
        opts = agent.default_options
        opts["model"] = "mutated"
        assert agent._settings.get("model") == "gpt-5.1-mini"

    def test_init_stores_instruction_directories(self) -> None:
        """Test that instruction_directories are retained for passthrough to the SDK."""
        agent = GitHubCopilotAgent(default_options=copilot_options({"instruction_directories": ["/my/instructions"]}))
        assert agent._default_options.get("instruction_directories") == ["/my/instructions"]

    def test_init_without_instruction_directories(self) -> None:
        """Test that instruction_directories are absent when not provided."""
        agent = GitHubCopilotAgent()
        assert "instruction_directories" not in agent._default_options

    def test_init_stores_skill_directories(self) -> None:
        """Test that skill_directories are retained for passthrough to the SDK."""
        agent = GitHubCopilotAgent(default_options=copilot_options({"skill_directories": ["/my/skills"]}))
        assert agent._default_options.get("skill_directories") == ["/my/skills"]

    def test_init_without_skill_directories(self) -> None:
        """Test that skill_directories are absent when not provided."""
        agent = GitHubCopilotAgent()
        assert "skill_directories" not in agent._default_options

    def test_init_stores_disabled_skills(self) -> None:
        """Test that disabled_skills are retained for passthrough to the SDK."""
        agent = GitHubCopilotAgent(default_options=copilot_options({"disabled_skills": ["skill-a"]}))
        assert agent._default_options.get("disabled_skills") == ["skill-a"]

    def test_init_without_disabled_skills(self) -> None:
        """Test that disabled_skills are absent when not provided."""
        agent = GitHubCopilotAgent()
        assert "disabled_skills" not in agent._default_options


class TestGitHubCopilotAgentLifecycle:
    """Test cases for agent lifecycle management."""

    async def test_start_creates_client(self) -> None:
        """Test that start creates a client if none provided."""
        with patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient:
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.get_status = AsyncMock(return_value=MagicMock(version=SUPPORTED_CLI_VERSION))
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent()
            await agent.start()

            MockClient.assert_called_once()
            mock_client.start.assert_called_once()
            assert agent._started is True  # type: ignore

    async def test_start_uses_existing_client(self, mock_client: MagicMock) -> None:
        """Test that start uses provided client."""
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        mock_client.start.assert_called_once()
        assert agent._started is True  # type: ignore

    async def test_start_idempotent(self, mock_client: MagicMock) -> None:
        """Test that calling start multiple times is safe."""
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()
        await agent.start()

        mock_client.start.assert_called_once()

    async def test_stop_cleans_up(self, mock_client: MagicMock, mock_session: MagicMock) -> None:
        """Test that stop resets started state."""
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        await agent.stop()

        assert agent._started is False  # type: ignore

    async def test_context_manager(self, mock_client: MagicMock) -> None:
        """Test async context manager usage."""
        async with GitHubCopilotAgent(client=mock_client) as agent:
            assert agent._started is True  # type: ignore

        # When client is provided externally, agent doesn't own it and won't stop it
        mock_client.stop.assert_not_called()
        assert agent._started is False  # type: ignore

    async def test_stop_calls_client_stop_when_agent_owns_client(self) -> None:
        """Test that stop calls client.stop() when agent created the client."""
        with patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient:
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.get_status = AsyncMock(return_value=MagicMock(version=SUPPORTED_CLI_VERSION))
            mock_client.stop = AsyncMock()
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent()
            await agent.start()
            await agent.stop()

            mock_client.stop.assert_called_once()

    @pytest.mark.parametrize("version", ["1.0.85", "1.0.85-3", "1.0.90-0.unstable.abc", "2.0.0"])
    async def test_start_accepts_supported_cli_version(self, mock_client: MagicMock, version: str) -> None:
        """Test that start succeeds when the CLI reports the minimum version or newer."""
        mock_client.get_status = AsyncMock(return_value=MagicMock(version=version))
        agent = GitHubCopilotAgent(client=mock_client)

        await agent.start()

        assert agent._started is True  # type: ignore

    @pytest.mark.parametrize("version", ["1.0.64", "1.0.84", "0.9.999", "dev", "", None])
    async def test_start_rejects_old_or_unreadable_cli_version(self, mock_client: MagicMock, version: Any) -> None:
        """Test that start fails when the CLI is too old or its version can't be read."""
        mock_client.get_status = AsyncMock(return_value=MagicMock(version=version))
        agent = GitHubCopilotAgent(client=mock_client)

        with pytest.raises(AgentException, match=r"version 1\.0\.85 or higher is required"):
            await agent.start()

        assert agent._started is False  # type: ignore
        mock_client.stop.assert_not_called()

    async def test_start_rejects_when_cli_status_fails(self, mock_client: MagicMock) -> None:
        """Test that start fails when the CLI version can't be queried."""
        mock_client.get_status = AsyncMock(side_effect=RuntimeError("status.get not supported"))
        agent = GitHubCopilotAgent(client=mock_client)

        with pytest.raises(AgentException, match="could not be determined"):
            await agent.start()

        assert agent._started is False  # type: ignore

    async def test_start_stops_owned_client_on_unsupported_cli_version(self) -> None:
        """Test that an agent-owned client is stopped when the CLI version is unsupported."""
        with patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient:
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.stop = AsyncMock()
            mock_client.get_status = AsyncMock(return_value=MagicMock(version="1.0.64"))
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent()
            with pytest.raises(AgentException):
                await agent.start()

            mock_client.stop.assert_called_once()

    async def test_start_stops_owned_client_when_cancelled_during_version_check(self) -> None:
        """Test that an agent-owned client is stopped when start is cancelled during the version check."""
        with patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient:
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.stop = AsyncMock()
            mock_client.get_status = AsyncMock(side_effect=asyncio.CancelledError())
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent()
            with pytest.raises(asyncio.CancelledError):
                await agent.start()

            mock_client.stop.assert_called_once()
            assert agent._started is False  # type: ignore

    async def test_start_concurrent_calls_check_version_once(self) -> None:
        """Test that concurrent start calls start the client and check the CLI version only once."""
        with patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient:
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.stop = AsyncMock()

            async def get_status() -> MagicMock:
                await asyncio.sleep(0)
                return MagicMock(version=SUPPORTED_CLI_VERSION)

            mock_client.get_status = AsyncMock(side_effect=get_status)
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent()
            await asyncio.gather(agent.start(), agent.start())

            MockClient.assert_called_once()
            mock_client.start.assert_called_once()
            mock_client.get_status.assert_called_once()
            mock_client.stop.assert_not_called()
            assert agent._started is True  # type: ignore

    async def test_start_creates_client_with_options(self) -> None:
        """Test that start creates client with cli_path and log_level from settings."""
        with patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient:
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.get_status = AsyncMock(return_value=MagicMock(version=SUPPORTED_CLI_VERSION))
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent(
                default_options=copilot_options({"cli_path": "/custom/path", "log_level": "debug"})
            )
            await agent.start()

            kwargs = MockClient.call_args.kwargs
            assert kwargs["connection"].path == "/custom/path"
            assert kwargs["log_level"] == "debug"

    async def test_start_passes_base_directory_to_client(self) -> None:
        """Test that base_directory is passed through to CopilotClient."""
        with patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient:
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.get_status = AsyncMock(return_value=MagicMock(version=SUPPORTED_CLI_VERSION))
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent(default_options=copilot_options({"base_directory": "/custom/copilot/home"}))
            await agent.start()

            kwargs = MockClient.call_args.kwargs
            assert kwargs["base_directory"] == "/custom/copilot/home"

    async def test_start_passes_telemetry_to_client(self) -> None:
        """Test that telemetry settings are passed to the Copilot client."""
        telemetry = {
            "exporter_type": "otlp-http",
            "otlp_endpoint": "http://localhost:4318",
            "otlp_protocol": "http/json",
            "capture_content": True,
        }
        with patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient:
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.get_status = AsyncMock(return_value=MagicMock(version=SUPPORTED_CLI_VERSION))
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent(
                default_options=copilot_options(cast(GitHubCopilotOptions, {"telemetry": telemetry}))
            )
            await agent.start()

            assert MockClient.call_args.kwargs["telemetry"] == telemetry

    async def test_start_parses_json_telemetry_string(self) -> None:
        """JSON strings from env/.env settings are parsed before reaching the client."""
        telemetry = {
            "exporter_type": "otlp-http",
            "otlp_endpoint": "http://localhost:4318",
            "capture_content": True,
        }
        with (
            patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient,
            patch.dict("os.environ", {"GITHUB_COPILOT_TELEMETRY": json.dumps(telemetry)}),
        ):
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.get_status = AsyncMock(return_value=MagicMock(version=SUPPORTED_CLI_VERSION))
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent()
            await agent.start()

            assert MockClient.call_args.kwargs["telemetry"] == telemetry

    async def test_start_ignores_malformed_telemetry_string(self) -> None:
        """A malformed telemetry JSON value is dropped instead of breaking startup."""
        with (
            patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient,
            patch.dict("os.environ", {"GITHUB_COPILOT_TELEMETRY": "{not json"}),
        ):
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.get_status = AsyncMock(return_value=MagicMock(version=SUPPORTED_CLI_VERSION))
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent()
            await agent.start()

            assert "telemetry" not in MockClient.call_args.kwargs

    async def test_start_ignores_non_object_telemetry_string(self) -> None:
        """Valid JSON that is not an object cannot be a TelemetryConfig and is dropped."""
        with (
            patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient,
            patch.dict("os.environ", {"GITHUB_COPILOT_TELEMETRY": "[1, 2]"}),
        ):
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.get_status = AsyncMock(return_value=MagicMock(version=SUPPORTED_CLI_VERSION))
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent()
            await agent.start()

            assert "telemetry" not in MockClient.call_args.kwargs

    async def test_start_base_directory_not_set_when_unspecified(self) -> None:
        """Test that base_directory is not included in client kwargs when not specified."""
        with patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient:
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.get_status = AsyncMock(return_value=MagicMock(version=SUPPORTED_CLI_VERSION))
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent()
            await agent.start()

            kwargs = MockClient.call_args.kwargs
            assert "base_directory" not in kwargs

    async def test_start_base_directory_from_env_variable(self) -> None:
        """Test that base_directory can be set via GITHUB_COPILOT_BASE_DIRECTORY env variable."""
        with (
            patch("agent_framework_github_copilot._agent.CopilotClient") as MockClient,
            patch.dict("os.environ", {"GITHUB_COPILOT_BASE_DIRECTORY": "/env/copilot/home"}),
        ):
            mock_client = MagicMock()
            mock_client.start = AsyncMock()
            mock_client.get_status = AsyncMock(return_value=MagicMock(version=SUPPORTED_CLI_VERSION))
            MockClient.return_value = mock_client

            agent = GitHubCopilotAgent()
            await agent.start()

            kwargs = MockClient.call_args.kwargs
            assert kwargs["base_directory"] == "/env/copilot/home"


class TestGitHubCopilotAgentRun:
    """Test cases for run method."""

    async def test_run_string_message(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test run method with string message."""
        mock_session.send_and_wait.return_value = assistant_message_event

        agent = GitHubCopilotAgent(client=mock_client)
        with patch("agent_framework_github_copilot._agent.mark_feature_used") as mark_feature_used:
            response = await agent.run("Hello")

        mark_feature_used.assert_called_once_with(FeatureIndex.GITHUB_COPILOT)
        assert isinstance(response, AgentResponse)
        assert len(response.messages) == 1
        assert response.messages[0].role == "assistant"
        assert response.messages[0].contents[0].text == "Test response"

    async def test_run_chat_message(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test run method with Message."""
        mock_session.send_and_wait.return_value = assistant_message_event

        agent = GitHubCopilotAgent(client=mock_client)
        chat_message = Message(role="user", contents=[Content.from_text("Hello")])
        response = await agent.run(chat_message)

        assert isinstance(response, AgentResponse)
        assert len(response.messages) == 1

    async def test_run_with_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test run method with existing session."""
        mock_session.send_and_wait.return_value = assistant_message_event

        agent = GitHubCopilotAgent(client=mock_client)
        session = AgentSession()
        response = await agent.run("Hello", session=session)

        assert isinstance(response, AgentResponse)
        assert session.service_session_id == mock_session.session_id

    async def test_run_with_runtime_options(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test run method with runtime options."""
        mock_session.send_and_wait.return_value = assistant_message_event

        agent = GitHubCopilotAgent(client=mock_client)
        response = await agent.run("Hello", options=cast(Any, {"timeout": 30}))

        assert isinstance(response, AgentResponse)

    async def test_run_captures_assistant_usage_event(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test non-streaming run captures assistant usage metadata from session events."""
        usage_data = AssistantUsageData(
            model="claude-sonnet-4-5",
            input_tokens=120,
            output_tokens=40,
            cache_read_tokens=7,
            cache_write_tokens=3,
            reasoning_tokens=11,
            finish_reason="stop",
        )
        usage_event = SessionEvent(
            data=usage_data,
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.ASSISTANT_USAGE,
        )
        second_usage_event = SessionEvent(
            data=AssistantUsageData(
                model="gpt-5.1-mini",
                input_tokens=5,
                output_tokens=2,
                finish_reason="length",
                content_filter_triggered=True,
            ),
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.ASSISTANT_USAGE,
        )
        empty_usage_event = SessionEvent(
            data=AssistantUsageData(model="gpt-5.1-mini"),
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.ASSISTANT_USAGE,
        )
        usage_handler: Any = None

        def mock_on(handler: Any) -> Any:
            nonlocal usage_handler
            usage_handler = handler
            return lambda: None

        async def mock_send_and_wait(*args: Any, **kwargs: Any) -> SessionEvent:
            usage_handler(usage_event)
            usage_handler(second_usage_event)
            usage_handler(empty_usage_event)
            return assistant_message_event

        mock_session.on = mock_on
        mock_session.send_and_wait = AsyncMock(side_effect=mock_send_and_wait)

        agent = GitHubCopilotAgent(client=mock_client)
        response = await agent.run("Hello")

        assert response.finish_reason == "content_filter"
        assert response.usage_details == {
            "input_token_count": 125,
            "output_token_count": 42,
            "total_token_count": 167,
            "cache_read_input_token_count": 7,
            "cache_creation_input_token_count": 3,
            "reasoning_output_token_count": 11,
        }
        assert response.additional_properties["model"] == "gpt-5.1-mini"

    async def test_run_empty_response(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test run method with no response event."""
        mock_session.send_and_wait.return_value = None

        agent = GitHubCopilotAgent(client=mock_client)
        response = await agent.run("Hello")

        assert isinstance(response, AgentResponse)
        assert len(response.messages) == 0

    async def test_run_auto_starts(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that run auto-starts the agent if not started."""
        mock_session.send_and_wait.return_value = assistant_message_event

        agent = GitHubCopilotAgent(client=mock_client)
        assert agent._started is False  # type: ignore

        await agent.run("Hello")

        assert agent._started is True  # type: ignore
        mock_client.start.assert_called_once()


class TestGitHubCopilotAgentRunStreaming:
    """Test cases for run(stream=True) method."""

    async def test_run_streaming_basic(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test basic streaming response."""
        events = [assistant_delta_event, session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        responses: list[AgentResponseUpdate] = []
        async for update in agent.run("Hello", stream=True):
            responses.append(update)

        assert len(responses) == 1
        assert isinstance(responses[0], AgentResponseUpdate)
        assert responses[0].role == "assistant"
        assert responses[0].contents[0].text == "Hello"
        assert responses[0].contents[0].merge_mode == "append"

    async def test_run_streaming_captures_assistant_usage_event(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test streaming final response includes assistant usage metadata."""
        usage_data = AssistantUsageData(
            model="gpt-5.1-mini",
            input_tokens=10,
            output_tokens=4,
            finish_reason="provider_specific_reason",
        )
        usage_event = SessionEvent(
            data=usage_data,
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.ASSISTANT_USAGE,
        )
        events = [assistant_delta_event, usage_event, session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        stream = agent.run("Hello", stream=True)
        async for _ in stream:
            pass
        response = await stream.get_final_response()

        assert response.text == "Hello"
        assert response.finish_reason == "provider_specific_reason"
        assert response.usage_details == {
            "input_token_count": 10,
            "output_token_count": 4,
            "total_token_count": 14,
        }
        assert response.additional_properties["model"] == "gpt-5.1-mini"

    async def test_run_streaming_sums_usage_across_multiple_model_calls(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test streaming sums per-call usage events instead of keeping only the last one."""
        usage_events = [
            SessionEvent(
                data=AssistantUsageData(model="gpt-5.1-mini", input_tokens=n * 100, output_tokens=n * 10),
                id=uuid4(),
                timestamp=datetime.now(timezone.utc),
                type=SessionEventType.ASSISTANT_USAGE,
            )
            for n in (1, 2, 3)
        ]
        events = [assistant_delta_event, *usage_events, session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        stream = agent.run("Hello", stream=True)
        async for _ in stream:
            pass
        response = await stream.get_final_response()

        assert response.usage_details == {
            "input_token_count": 600,
            "output_token_count": 60,
            "total_token_count": 660,
        }

    async def test_run_streaming_with_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test streaming with existing session."""

        def mock_on(handler: Any) -> Any:
            handler(session_idle_event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        session = AgentSession()

        async for _ in agent.run("Hello", session=session, stream=True):
            pass

        assert session.service_session_id == mock_session.session_id

    async def test_run_streaming_error(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_error_event: SessionEvent,
    ) -> None:
        """Test streaming error handling."""

        def mock_on(handler: Any) -> Any:
            handler(session_error_event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)

        with pytest.raises(AgentException, match="session error"):
            async for _ in agent.run("Hello", stream=True):
                pass

    async def test_run_streaming_auto_starts(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that run(stream=True) auto-starts the agent if not started."""

        def mock_on(handler: Any) -> Any:
            handler(session_idle_event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        assert agent._started is False  # type: ignore

        async for _ in agent.run("Hello", stream=True):
            pass

        assert agent._started is True  # type: ignore
        mock_client.start.assert_called_once()

    async def test_run_streaming_tool_execution_start(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that TOOL_EXECUTION_START events produce function_call content."""
        tool_event_data = MagicMock()
        tool_event_data.tool_call_id = "call_abc123"
        tool_event_data.tool_name = "get_weather"
        tool_event_data.arguments = {"city": "Seattle"}

        tool_event = SessionEvent(
            data=tool_event_data,
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.TOOL_EXECUTION_START,
        )

        def mock_on(handler: Any) -> Any:
            handler(tool_event)
            handler(session_idle_event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        responses: list[AgentResponseUpdate] = []
        async for update in agent.run("What's the weather?", stream=True):
            responses.append(update)

        assert len(responses) == 1
        assert responses[0].role == "assistant"
        content = responses[0].contents[0]
        assert content.type == "function_call"
        assert content.call_id == "call_abc123"
        assert content.name == "get_weather"
        assert content.arguments == {"city": "Seattle"}
        assert content.hosted is True
        assert content.raw_representation is tool_event_data

    async def test_run_streaming_tool_execution_complete(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that TOOL_EXECUTION_COMPLETE events produce function_result content."""
        tool_event_data = MagicMock()
        tool_event_data.tool_call_id = "call_abc123"
        tool_event_data.result = ToolExecutionCompleteResult(content="Sunny, 72°F")
        tool_event_data.success = True
        tool_event_data.error = None

        tool_event = SessionEvent(
            data=tool_event_data,
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.TOOL_EXECUTION_COMPLETE,
        )

        def mock_on(handler: Any) -> Any:
            handler(tool_event)
            handler(session_idle_event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        responses: list[AgentResponseUpdate] = []
        async for update in agent.run("What's the weather?", stream=True):
            responses.append(update)

        assert len(responses) == 1
        assert responses[0].role == "tool"
        content = responses[0].contents[0]
        assert content.type == "function_result"
        assert content.call_id == "call_abc123"
        assert content.result == "Sunny, 72°F"
        assert content.exception is None
        assert content.raw_representation is tool_event_data

    async def test_run_streaming_tool_execution_missing_fields(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that missing tool fields fall back to empty strings."""
        tool_event_data = MagicMock(spec=[])  # No attributes

        tool_event = SessionEvent(
            data=tool_event_data,
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.TOOL_EXECUTION_START,
        )

        def mock_on(handler: Any) -> Any:
            handler(tool_event)
            handler(session_idle_event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        responses: list[AgentResponseUpdate] = []
        async for update in agent.run("Hello", stream=True):
            responses.append(update)

        assert len(responses) == 1
        content = responses[0].contents[0]
        assert content.type == "function_call"
        assert content.call_id == ""
        assert content.name == ""
        assert content.arguments is None

    async def test_run_streaming_tool_result_none(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that a tool result with None result object produces empty string."""
        tool_event_data = MagicMock()
        tool_event_data.tool_call_id = "call_xyz"
        tool_event_data.result = None
        tool_event_data.success = True
        tool_event_data.error = None

        tool_event = SessionEvent(
            data=tool_event_data,
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.TOOL_EXECUTION_COMPLETE,
        )

        def mock_on(handler: Any) -> Any:
            handler(tool_event)
            handler(session_idle_event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        responses: list[AgentResponseUpdate] = []
        async for update in agent.run("Hello", stream=True):
            responses.append(update)

        assert len(responses) == 1
        content = responses[0].contents[0]
        assert content.type == "function_result"
        assert content.call_id == "call_xyz"
        assert content.result == ""
        assert content.exception is None

    async def test_run_streaming_tool_execution_failure(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that a failed tool result surfaces the error as exception."""
        tool_event_data = MagicMock()
        tool_event_data.tool_call_id = "call_fail"
        tool_event_data.result = ToolExecutionCompleteResult(content="Error: connection timeout")
        tool_event_data.success = False
        tool_event_data.error = ToolExecutionCompleteError(message="connection timeout")

        tool_event = SessionEvent(
            data=tool_event_data,
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.TOOL_EXECUTION_COMPLETE,
        )

        def mock_on(handler: Any) -> Any:
            handler(tool_event)
            handler(session_idle_event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        responses: list[AgentResponseUpdate] = []
        async for update in agent.run("Hello", stream=True):
            responses.append(update)

        assert len(responses) == 1
        content = responses[0].contents[0]
        assert content.type == "function_result"
        assert content.call_id == "call_fail"
        assert content.result == "Error: connection timeout"
        assert content.exception == "connection timeout"

    async def test_run_streaming_tool_execution_failure_string_error(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that a failed tool result with a string error is surfaced."""
        tool_event_data = MagicMock()
        tool_event_data.tool_call_id = "call_fail2"
        tool_event_data.result = ToolExecutionCompleteResult(content="")
        tool_event_data.success = False
        tool_event_data.error = "something went wrong"

        tool_event = SessionEvent(
            data=tool_event_data,
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.TOOL_EXECUTION_COMPLETE,
        )

        def mock_on(handler: Any) -> Any:
            handler(tool_event)
            handler(session_idle_event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        responses: list[AgentResponseUpdate] = []
        async for update in agent.run("Hello", stream=True):
            responses.append(update)

        assert len(responses) == 1
        content = responses[0].contents[0]
        assert content.type == "function_result"
        assert content.call_id == "call_fail2"
        assert content.exception == "something went wrong"

    async def test_run_streaming_tool_execution_success_with_error_field(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that a successful tool result with error field does not propagate exception."""
        tool_event_data = MagicMock()
        tool_event_data.tool_call_id = "call_ok"
        tool_event_data.result = ToolExecutionCompleteResult(content="partial result")
        tool_event_data.success = True
        tool_event_data.error = "some warning"

        tool_event = SessionEvent(
            data=tool_event_data,
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.TOOL_EXECUTION_COMPLETE,
        )

        def mock_on(handler: Any) -> Any:
            handler(tool_event)
            handler(session_idle_event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        responses: list[AgentResponseUpdate] = []
        async for update in agent.run("Hello", stream=True):
            responses.append(update)

        assert len(responses) == 1
        content = responses[0].contents[0]
        assert content.type == "function_result"
        assert content.call_id == "call_ok"
        assert content.result == "partial result"
        assert content.exception is None

    async def test_run_streaming_tool_complete_missing_fields(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that missing fields on TOOL_EXECUTION_COMPLETE fall back to defaults."""
        tool_event_data = MagicMock(spec=[])  # No attributes

        tool_event = SessionEvent(
            data=tool_event_data,
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.TOOL_EXECUTION_COMPLETE,
        )

        def mock_on(handler: Any) -> Any:
            handler(tool_event)
            handler(session_idle_event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        responses: list[AgentResponseUpdate] = []
        async for update in agent.run("Hello", stream=True):
            responses.append(update)

        assert len(responses) == 1
        content = responses[0].contents[0]
        assert content.type == "function_result"
        assert content.call_id == ""
        assert content.result == ""
        assert content.exception is None

    async def test_run_streaming_tool_call_and_result_sequence(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test a full streaming sequence: text delta, tool call, tool result, text delta."""
        # Tool call event
        call_data = MagicMock()
        call_data.tool_call_id = "call_001"
        call_data.tool_name = "search"
        call_data.arguments = {"query": "weather"}
        tool_call_event = SessionEvent(
            data=call_data,
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.TOOL_EXECUTION_START,
        )

        # Tool result event
        result_data = MagicMock()
        result_data.tool_call_id = "call_001"
        result_data.result = ToolExecutionCompleteResult(content="72°F and sunny")
        result_data.success = True
        result_data.error = None
        tool_result_event = SessionEvent(
            data=result_data,
            id=uuid4(),
            timestamp=datetime.now(timezone.utc),
            type=SessionEventType.TOOL_EXECUTION_COMPLETE,
        )

        # Final text delta
        final_delta = create_session_event(
            SessionEventType.ASSISTANT_MESSAGE_DELTA,
            delta_content="The weather is sunny.",
            message_id="msg-2",
        )

        events = [assistant_delta_event, tool_call_event, tool_result_event, final_delta, session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        responses: list[AgentResponseUpdate] = []
        async for update in agent.run("What's the weather?", stream=True):
            responses.append(update)

        assert len(responses) == 4
        assert responses[0].role == "assistant"
        assert responses[0].contents[0].type == "text"
        assert responses[1].role == "assistant"
        assert responses[1].contents[0].type == "function_call"
        assert responses[2].role == "tool"
        assert responses[2].contents[0].type == "function_result"
        assert responses[3].role == "assistant"
        assert responses[3].contents[0].type == "text"


class TestGitHubCopilotAgentStructuredOutput:
    """Test cases for response_format (structured output) support."""

    class Answer(BaseModel):
        value: int

    async def test_run_passes_response_format_as_response_schema(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """response_format is forwarded to send_and_wait and parsed into AgentResponse.value."""
        mock_session.send_and_wait.return_value = create_session_event(
            SessionEventType.ASSISTANT_MESSAGE, content='{"value": 42}', message_id="msg-1"
        )

        agent = GitHubCopilotAgent(client=mock_client)
        response = await agent.run("What is 19 + 23?", options=cast(Any, {"response_format": self.Answer}))

        assert mock_session.send_and_wait.call_args.kwargs["response_schema"] is self.Answer
        assert response.value == self.Answer(value=42)

    async def test_run_uses_default_options_response_format(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """response_format from default_options is used and not leaked into create_session."""
        mock_session.send_and_wait.return_value = create_session_event(
            SessionEventType.ASSISTANT_MESSAGE, content='{"value": 7}', message_id="msg-1"
        )

        agent = GitHubCopilotAgent(client=mock_client, default_options=cast(Any, {"response_format": self.Answer}))
        response = await agent.run("Hi")

        assert mock_session.send_and_wait.call_args.kwargs["response_schema"] is self.Answer
        assert "response_format" not in mock_client.create_session.call_args.kwargs
        assert response.value == self.Answer(value=7)

    async def test_run_accepts_json_schema_mapping(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """A JSON Schema mapping is forwarded unchanged."""
        schema = {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]}
        mock_session.send_and_wait.return_value = create_session_event(
            SessionEventType.ASSISTANT_MESSAGE, content='{"value": 1}', message_id="msg-1"
        )

        agent = GitHubCopilotAgent(client=mock_client)
        response = await agent.run("Hi", options=cast(Any, {"response_format": schema}))

        assert mock_session.send_and_wait.call_args.kwargs["response_schema"] == schema
        assert response.value == {"value": 1}

    async def test_run_without_response_format_sends_no_schema(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """No schema is sent when response_format is not set."""
        mock_session.send_and_wait.return_value = assistant_message_event

        agent = GitHubCopilotAgent(client=mock_client)
        await agent.run("Hi")

        assert mock_session.send_and_wait.call_args.kwargs["response_schema"] is None

    async def test_run_converts_mapping_schema_to_plain_dict(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Non-dict mappings are converted to plain dicts so the SDK can serialize them."""
        schema = MappingProxyType({
            "type": "object",
            "properties": MappingProxyType({"value": MappingProxyType({"type": "integer"})}),
        })
        mock_session.send_and_wait.return_value = create_session_event(
            SessionEventType.ASSISTANT_MESSAGE, content='{"value": 1}', message_id="msg-1"
        )

        agent = GitHubCopilotAgent(client=mock_client)
        await agent.run("Hi", options=cast(Any, {"response_format": schema}))

        sent = mock_session.send_and_wait.call_args.kwargs["response_schema"]
        assert type(sent) is dict
        assert type(sent["properties"]["value"]) is dict
        json.dumps(sent)

    async def test_run_parses_aliased_model_by_alias(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Aliased models are validated by alias only, matching the schema sent to the SDK."""

        class Aliased(BaseModel):
            model_config = ConfigDict(validate_by_alias=False, validate_by_name=True)
            item_count: int = Field(alias="itemCount")

        mock_session.send_and_wait.return_value = create_session_event(
            SessionEventType.ASSISTANT_MESSAGE, content='{"itemCount": 3}', message_id="msg-1"
        )
        # Core validation with the model's own settings would fail here.
        with pytest.raises(ValidationError):
            Aliased.model_validate_json('{"itemCount": 3}')

        agent = GitHubCopilotAgent(client=mock_client)
        response = await agent.run("Hi", options=cast(Any, {"response_format": Aliased}))

        assert response.value is not None
        assert response.value.item_count == 3

    class Defaulted(BaseModel):
        model_config = ConfigDict(validate_by_alias=False, validate_by_name=True)
        item_count: int = Field(default=0, alias="itemCount")

    async def test_run_keeps_provider_value_for_defaulted_aliased_field(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """An alias-keyed value is not lost to the field default (non-streaming)."""
        mock_session.send_and_wait.return_value = create_session_event(
            SessionEventType.ASSISTANT_MESSAGE, content='{"itemCount": 3}', message_id="msg-1"
        )

        agent = GitHubCopilotAgent(client=mock_client)
        response = await agent.run("Hi", options=cast(Any, {"response_format": self.Defaulted}))

        assert response.value is not None
        assert response.value.item_count == 3

    async def test_streaming_keeps_provider_value_for_defaulted_aliased_field(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """An alias-keyed value is not lost to the field default (streaming)."""
        events = [
            create_session_event(
                SessionEventType.ASSISTANT_MESSAGE_DELTA, delta_content='{"itemCount": 3}', message_id="root"
            ),
            create_session_event(SessionEventType.SESSION_IDLE),
        ]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        stream = agent.run("Hi", stream=True, options=cast(Any, {"response_format": self.Defaulted}))
        async for _ in stream:
            pass
        response = await stream.get_final_response()

        assert response.value is not None
        assert response.value.item_count == 3

    async def test_streaming_value_ignores_trailing_subagent_text(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """A sub-agent delta after the root answer does not replace the structured value."""
        child = create_session_event(
            SessionEventType.ASSISTANT_MESSAGE_DELTA, delta_content="child chatter", message_id="child"
        )
        child.agent_id = "sub-agent"
        events = [
            create_session_event(
                SessionEventType.ASSISTANT_MESSAGE_DELTA, delta_content='{"value": 9}', message_id="root"
            ),
            child,
            create_session_event(SessionEventType.SESSION_IDLE),
        ]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        stream = agent.run("Hi", stream=True, options=cast(Any, {"response_format": self.Answer}))
        texts = [u.text async for u in stream]
        response = await stream.get_final_response()

        assert "child chatter" in "".join(texts)
        assert response.value == self.Answer(value=9)

    async def test_streaming_ignores_subagent_idle_before_root_answer(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """A sub-agent idle event does not end the stream or drop the root structured answer."""
        child_idle = create_session_event(SessionEventType.SESSION_IDLE)
        child_idle.agent_id = "sub-agent"
        events = [
            create_session_event(SessionEventType.ASSISTANT_MESSAGE_DELTA, delta_content="preamble", message_id="pre"),
            child_idle,
            create_session_event(
                SessionEventType.ASSISTANT_MESSAGE_DELTA, delta_content='{"value": 11}', message_id="root"
            ),
            create_session_event(SessionEventType.SESSION_IDLE),
        ]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        stream = agent.run("Hi", stream=True, options=cast(Any, {"response_format": self.Answer}))
        texts = [u.text async for u in stream]
        response = await stream.get_final_response()

        assert '{"value": 11}' in "".join(texts)
        assert response.value is not None
        assert response.value.value == 11

    @staticmethod
    def _replay(mock_session: MagicMock, events: list[SessionEvent]) -> None:
        mock_session.send.return_value = "req-1"

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

    async def _stream_value(self, mock_client: MagicMock) -> tuple[list[str], Any]:
        agent = GitHubCopilotAgent(client=mock_client)
        stream = agent.run("Hi", stream=True, options=cast(Any, {"response_format": self.Answer}))
        texts = [u.text async for u in stream]
        return texts, await stream.get_final_response()

    async def test_streaming_ignores_events_from_an_earlier_request(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """An earlier request's root answer and idle must not supply or end this run."""
        self._replay(
            mock_session,
            [
                create_session_event(
                    SessionEventType.ASSISTANT_MESSAGE_DELTA, delta_content='{"value": 1}', message_id="old"
                ),
                create_session_event(SessionEventType.SESSION_IDLE),
                create_session_event(SessionEventType.USER_MESSAGE, message_id="req-1"),
                create_session_event(
                    SessionEventType.ASSISTANT_MESSAGE_DELTA, delta_content='{"value": 2}', message_id="new"
                ),
                create_session_event(SessionEventType.SESSION_IDLE),
            ],
        )

        texts, response = await self._stream_value(mock_client)

        assert "".join(texts) == '{"value": 2}'
        assert response.value is not None
        assert response.value.value == 2

    async def test_streaming_rejects_aborted_root_idle(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """An aborted idle is an error, not a successful structured result."""
        aborted_idle = create_session_event(SessionEventType.SESSION_IDLE)
        aborted_data: Any = aborted_idle.data
        aborted_data.aborted = True
        self._replay(
            mock_session,
            [
                create_session_event(SessionEventType.USER_MESSAGE, message_id="req-1"),
                create_session_event(
                    SessionEventType.ASSISTANT_MESSAGE_DELTA, delta_content='{"value": 1}', message_id="m1"
                ),
                aborted_idle,
            ],
        )

        with pytest.raises(AgentException, match="aborted"):
            await self._stream_value(mock_client)

    async def test_streaming_ignores_autopilot_idle_until_final_response(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """An autopilot idle does not end the stream; the later final root response is used."""
        autopilot_idle = create_session_event(SessionEventType.SESSION_IDLE)
        autopilot_data: Any = autopilot_idle.data
        autopilot_data.mode = "autopilot"
        self._replay(
            mock_session,
            [
                create_session_event(SessionEventType.USER_MESSAGE, message_id="req-1"),
                create_session_event(
                    SessionEventType.ASSISTANT_MESSAGE_DELTA, delta_content='{"value": 1}', message_id="m1"
                ),
                autopilot_idle,
                create_session_event(
                    SessionEventType.ASSISTANT_MESSAGE_DELTA, delta_content='{"value": 2}', message_id="m2"
                ),
                create_session_event(SessionEventType.SESSION_IDLE),
            ],
        )

        _, response = await self._stream_value(mock_client)

        assert response.value is not None
        assert response.value.value == 2

    async def test_streaming_passes_response_format_and_parses_value(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Streaming forwards the schema to send and parses the final value after the stream."""
        events = [
            create_session_event(SessionEventType.ASSISTANT_MESSAGE_DELTA, delta_content='{"value": ', message_id="m"),
            create_session_event(SessionEventType.ASSISTANT_MESSAGE_DELTA, delta_content="5}", message_id="m"),
            create_session_event(SessionEventType.SESSION_IDLE),
        ]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

        agent = GitHubCopilotAgent(client=mock_client)
        stream = agent.run("Hi", stream=True, options=cast(Any, {"response_format": self.Answer}))
        async for _ in stream:
            pass
        response = await stream.get_final_response()

        assert mock_session.send.call_args.kwargs["response_schema"] is self.Answer
        assert response.value == self.Answer(value=5)


class TestGitHubCopilotAgentSessionManagement:
    """Test cases for session management."""

    async def test_session_resumed_for_same_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that subsequent calls on the same session resume the session."""
        mock_session.send_and_wait.return_value = assistant_message_event

        agent = GitHubCopilotAgent(client=mock_client)
        session = AgentSession()

        await agent.run("Hello", session=session)
        await agent.run("World", session=session)

        mock_client.create_session.assert_called_once()
        mock_client.resume_session.assert_called_once_with(
            mock_session.session_id,
            tools=unittest.mock.ANY,
            streaming=unittest.mock.ANY,
            model=unittest.mock.ANY,
            on_permission_request=unittest.mock.ANY,
            enable_file_hooks=unittest.mock.ANY,
            hooks=unittest.mock.ANY,
        )

    async def test_session_config_includes_model(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that session config includes model setting."""
        agent = GitHubCopilotAgent(client=mock_client, default_options=copilot_options({"model": "claude-sonnet-4"}))
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["model"] == "claude-sonnet-4"

    async def test_session_config_includes_instructions(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that session config includes instructions from direct parameter."""
        agent = GitHubCopilotAgent(
            instructions="You are a helpful assistant.",
            client=mock_client,
        )
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["system_message"]["mode"] == "append"
        assert config["system_message"]["content"] == "You are a helpful assistant."

    async def test_runtime_options_take_precedence_over_default(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that runtime options from run() take precedence over default_options."""
        agent = GitHubCopilotAgent(
            instructions="Default instructions",
            client=mock_client,
        )
        await agent.start()

        runtime_options: dict[str, Any] = {"system_message": {"mode": "replace", "content": "Runtime instructions"}}
        await agent._get_or_create_session(  # type: ignore
            AgentSession(),
            runtime_options=runtime_options,
        )

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["system_message"]["mode"] == "replace"
        assert config["system_message"]["content"] == "Runtime instructions"

    async def test_session_config_includes_streaming_flag(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that session config includes the streaming flag."""
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        await agent._get_or_create_session(AgentSession(), streaming=True)  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["streaming"] is True

    async def test_resume_session_with_existing_service_session_id(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that session is resumed when session has a service_session_id."""
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        session = AgentSession()
        session.service_session_id = "existing-session-id"

        await agent._get_or_create_session(session)  # type: ignore

        mock_client.create_session.assert_not_called()
        mock_client.resume_session.assert_called_once()
        call_args = mock_client.resume_session.call_args
        assert call_args[0][0] == "existing-session-id"

    async def test_resume_session_includes_tools_and_permissions(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that resumed session config includes tools and permission handler."""
        from copilot.session import PermissionDecisionApproveOnce, PermissionRequestResult
        from copilot.session_events import PermissionRequest

        def my_handler(request: PermissionRequest, context: PermissionInvocation) -> PermissionRequestResult:
            return PermissionDecisionApproveOnce()

        def my_tool(arg: str) -> str:
            """A test tool."""
            return arg

        agent = GitHubCopilotAgent(
            client=mock_client,
            tools=[my_tool],
            default_options=copilot_options({"on_permission_request": my_handler}),
        )
        await agent.start()

        session = AgentSession()
        session.service_session_id = "existing-session-id"

        await agent._get_or_create_session(session)  # type: ignore

        mock_client.resume_session.assert_called_once()
        call_args = mock_client.resume_session.call_args
        config = call_args.kwargs
        assert "tools" in config
        assert "on_permission_request" in config

    async def test_instruction_directories_passed_to_create_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that instruction_directories are passed through to create_session."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"instruction_directories": ["/path/to/instructions", "/other/path"]}),
        )
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["instruction_directories"] == ["/path/to/instructions", "/other/path"]

    async def test_instruction_directories_runtime_override(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that runtime instruction_directories take precedence over defaults."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"instruction_directories": ["/default/path"]}),
        )
        await agent.start()

        runtime_options: GitHubCopilotOptions = {"instruction_directories": ["/runtime/path"]}
        await agent._get_or_create_session(AgentSession(), runtime_options=runtime_options)  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["instruction_directories"] == ["/runtime/path"]

    async def test_instruction_directories_none_when_not_specified(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that instruction_directories is omitted when not specified."""
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert "instruction_directories" not in config

    async def test_instruction_directories_empty_list_clears_defaults(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that an explicit empty list at runtime clears the agent-level defaults."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"instruction_directories": ["/default/path"]}),
        )
        await agent.start()

        runtime_options: GitHubCopilotOptions = {"instruction_directories": []}
        await agent._get_or_create_session(AgentSession(), runtime_options=runtime_options)  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["instruction_directories"] == []

    async def test_instruction_directories_override_on_resumed_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that instruction_directories override works on resumed sessions."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"instruction_directories": ["/default/path"]}),
        )
        await agent.start()

        # Simulate a session that already has a service_session_id (resume path)
        session = AgentSession()
        session.service_session_id = "existing-session-id"

        runtime_options: GitHubCopilotOptions = {"instruction_directories": ["/override/path"]}
        await agent._get_or_create_session(session, runtime_options=runtime_options)  # type: ignore

        call_args = mock_client.resume_session.call_args
        config = call_args.kwargs
        assert config["instruction_directories"] == ["/override/path"]

    async def test_skill_directories_passed_to_create_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that skill_directories are passed through to create_session."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"skill_directories": ["/path/to/skills", "/other/skills"]}),
        )
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["skill_directories"] == ["/path/to/skills", "/other/skills"]

    async def test_skill_directories_runtime_override(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that runtime skill_directories take precedence over defaults."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"skill_directories": ["/default/skills"]}),
        )
        await agent.start()

        runtime_options: GitHubCopilotOptions = {"skill_directories": ["/runtime/skills"]}
        await agent._get_or_create_session(AgentSession(), runtime_options=runtime_options)  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["skill_directories"] == ["/runtime/skills"]

    async def test_skill_directories_none_when_not_specified(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that skill_directories is omitted when not specified."""
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert "skill_directories" not in config

    async def test_skill_directories_empty_list_clears_defaults(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that an explicit empty list at runtime clears the agent-level defaults."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"skill_directories": ["/default/skills"]}),
        )
        await agent.start()

        runtime_options: GitHubCopilotOptions = {"skill_directories": []}
        await agent._get_or_create_session(AgentSession(), runtime_options=runtime_options)  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["skill_directories"] == []

    async def test_skill_directories_override_on_resumed_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that skill_directories override works on resumed sessions."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"skill_directories": ["/default/skills"]}),
        )
        await agent.start()

        # Simulate a session that already has a service_session_id (resume path)
        session = AgentSession()
        session.service_session_id = "existing-session-id"

        runtime_options: GitHubCopilotOptions = {"skill_directories": ["/override/skills"]}
        await agent._get_or_create_session(session, runtime_options=runtime_options)  # type: ignore

        call_args = mock_client.resume_session.call_args
        config = call_args.kwargs
        assert config["skill_directories"] == ["/override/skills"]

    async def test_disabled_skills_passed_to_create_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that disabled_skills are passed through to create_session."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"disabled_skills": ["skill-a", "skill-b"]}),
        )
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["disabled_skills"] == ["skill-a", "skill-b"]

    async def test_disabled_skills_runtime_override(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that runtime disabled_skills take precedence over defaults."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"disabled_skills": ["default-skill"]}),
        )
        await agent.start()

        runtime_options: GitHubCopilotOptions = {"disabled_skills": ["runtime-skill"]}
        await agent._get_or_create_session(AgentSession(), runtime_options=runtime_options)  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["disabled_skills"] == ["runtime-skill"]

    async def test_disabled_skills_none_when_not_specified(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that disabled_skills is omitted when not specified."""
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert "disabled_skills" not in config

    async def test_disabled_skills_empty_list_clears_defaults(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that an explicit empty list at runtime clears the agent-level defaults."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"disabled_skills": ["default-skill"]}),
        )
        await agent.start()

        runtime_options: GitHubCopilotOptions = {"disabled_skills": []}
        await agent._get_or_create_session(AgentSession(), runtime_options=runtime_options)  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["disabled_skills"] == []

    async def test_disabled_skills_override_on_resumed_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that disabled_skills override works on resumed sessions."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"disabled_skills": ["default-skill"]}),
        )
        await agent.start()

        # Simulate a session that already has a service_session_id (resume path)
        session = AgentSession()
        session.service_session_id = "existing-session-id"

        runtime_options: GitHubCopilotOptions = {"disabled_skills": ["override-skill"]}
        await agent._get_or_create_session(session, runtime_options=runtime_options)  # type: ignore

        call_args = mock_client.resume_session.call_args
        config = call_args.kwargs
        assert config["disabled_skills"] == ["override-skill"]


class TestGitHubCopilotAgentMCPServers:
    """Test cases for MCP server configuration."""

    async def test_mcp_servers_passed_to_create_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that mcp_servers are passed through to create_session config."""
        from copilot.session import MCPServerConfig

        mcp_servers: dict[str, MCPServerConfig] = {
            "filesystem": {
                "type": "stdio",
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
                "tools": ["*"],
            },
            "remote": {
                "type": "http",
                "url": "https://example.com/mcp",
                "tools": ["*"],
            },
        }

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"mcp_servers": mcp_servers}),
        )
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert "mcp_servers" in config
        assert "filesystem" in config["mcp_servers"]
        assert "remote" in config["mcp_servers"]
        assert config["mcp_servers"]["filesystem"]["command"] == "npx"
        assert config["mcp_servers"]["remote"]["url"] == "https://example.com/mcp"

    async def test_mcp_servers_passed_to_resume_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that mcp_servers are passed through to resume_session config."""
        from copilot.session import MCPServerConfig

        mcp_servers: dict[str, MCPServerConfig] = {
            "test-server": {
                "type": "stdio",
                "command": "echo",
                "args": ["hello"],
                "tools": ["*"],
            },
        }

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"mcp_servers": mcp_servers}),
        )
        await agent.start()

        session = AgentSession()
        session.service_session_id = "existing-session-id"

        await agent._get_or_create_session(session)  # type: ignore

        mock_client.resume_session.assert_called_once()
        call_args = mock_client.resume_session.call_args
        config = call_args.kwargs
        assert "mcp_servers" in config
        assert "test-server" in config["mcp_servers"]

    async def test_session_config_excludes_mcp_servers_when_not_set(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that session config does not include mcp_servers when not set."""
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert "mcp_servers" not in config


class TestGitHubCopilotAgentProvider:
    """Test cases for provider configuration (BYOK / Managed Identity)."""

    async def test_provider_passed_to_create_session(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Test that provider config is passed through to create_session."""
        from copilot.session import ProviderConfig

        provider: ProviderConfig = {
            "type": "azure",
            "base_url": "https://my-resource.openai.azure.com",
            "bearer_token": "test-token",
        }

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"provider": provider}),
        )
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["provider"]["type"] == "azure"
        assert config["provider"]["base_url"] == "https://my-resource.openai.azure.com"
        assert config["provider"]["bearer_token"] == "test-token"

    async def test_provider_passed_to_resume_session(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Test that provider config is passed through to resume_session."""
        from copilot.session import ProviderConfig

        provider: ProviderConfig = {
            "type": "azure",
            "base_url": "https://my-resource.openai.azure.com",
            "bearer_token": "test-token",
        }

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"provider": provider}),
        )
        await agent.start()

        session = AgentSession()
        session.service_session_id = "existing-session-id"

        await agent._get_or_create_session(session)  # type: ignore

        mock_client.resume_session.assert_called_once()
        call_args = mock_client.resume_session.call_args
        config = call_args.kwargs
        assert config["provider"]["type"] == "azure"

    async def test_session_config_excludes_provider_when_not_set(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Test that provider is omitted from session config when not set."""
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert "provider" not in config

    async def test_resume_session_excludes_provider_when_not_set(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Test that provider is omitted from resume session config when not set."""
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        session = AgentSession()
        session.service_session_id = "existing-session-id"

        await agent._get_or_create_session(session)  # type: ignore

        call_args = mock_client.resume_session.call_args
        config = call_args.kwargs
        assert "provider" not in config

    async def test_runtime_provider_takes_precedence(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Test that runtime provider options override default_options provider."""
        from copilot.session import ProviderConfig

        default_provider: ProviderConfig = {
            "type": "azure",
            "base_url": "https://default.openai.azure.com",
            "bearer_token": "default-token",
        }
        runtime_provider: ProviderConfig = {
            "type": "openai",
            "base_url": "https://runtime.openai.com",
            "api_key": "runtime-key",
        }

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"provider": default_provider}),
        )
        await agent.start()

        await agent._get_or_create_session(  # type: ignore
            AgentSession(),
            runtime_options={"provider": runtime_provider},
        )

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["provider"]["type"] == "openai"
        assert config["provider"]["base_url"] == "https://runtime.openai.com"

    async def test_provider_retained_in_default_options(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Test that provider is retained in _default_options for passthrough to the SDK."""
        from copilot.session import ProviderConfig

        provider: ProviderConfig = {
            "type": "azure",
            "base_url": "https://my-resource.openai.azure.com",
            "bearer_token": "test-token",
        }

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"provider": provider, "model": "gpt-5"}),
        )

        # model is consumed into settings; provider rides through default_options.
        assert "model" not in agent._default_options
        assert agent._default_options["provider"]["type"] == "azure"

    async def test_provider_coexists_with_other_options(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Test that provider works alongside model, tools, and mcp_servers."""
        from copilot.session import MCPServerConfig, ProviderConfig

        provider: ProviderConfig = {
            "type": "azure",
            "base_url": "https://my-resource.openai.azure.com",
            "bearer_token": "test-token",
        }
        mcp_servers: dict[str, MCPServerConfig] = {
            "test-server": {
                "type": "stdio",
                "command": "echo",
                "args": ["hello"],
                "tools": ["*"],
            },
        }

        def my_tool(arg: str) -> str:
            """A test tool."""
            return arg

        agent = GitHubCopilotAgent(
            client=mock_client,
            tools=[my_tool],
            default_options=copilot_options({
                "model": "gpt-5",
                "provider": provider,
                "mcp_servers": mcp_servers,
            }),
        )
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert config["provider"]["type"] == "azure"
        assert config["model"] == "gpt-5"
        assert config["mcp_servers"] is not None
        assert config["tools"] is not None


class TestGitHubCopilotAgentOptionsPassthrough:
    """Regression tests for the options-passthrough contract of _build_session_kwargs."""

    async def test_arbitrary_option_forwarded_verbatim(
        self,
        mock_client: MagicMock,
    ) -> None:
        """An option without a dedicated mapping is forwarded verbatim to create_session."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=cast(Any, {"reasoning_effort": "high", "context_tier": "large"}),
        )
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        config = mock_client.create_session.call_args.kwargs
        assert config["reasoning_effort"] == "high"
        assert config["context_tier"] == "large"

    async def test_mcp_tool_is_rejected_with_the_native_configuration(
        self,
        mock_client: MagicMock,
    ) -> None:
        """An MCP server cannot keep its framework behavior here, so it is refused, not dropped."""
        with pytest.raises(TypeError, match="mcp_servers"):
            GitHubCopilotAgent(client=mock_client, tools=[MCPStdioTool(name="weather", command="python")])

    async def test_mcp_tool_in_a_tuple_is_rejected(
        self,
        mock_client: MagicMock,
    ) -> None:
        """``tools`` takes any sequence, so a tuple must not slip past the refusal."""
        with pytest.raises(TypeError, match="mcp_servers"):
            GitHubCopilotAgent(client=mock_client, tools=(MCPStdioTool(name="weather", command="python"),))

    async def test_mcp_tool_from_default_options_is_rejected(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Tools reach the SDK from the options too, so the refusal cannot live in the constructor alone."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=cast(Any, {"tools": [MCPStdioTool(name="weather", command="python")]}),
        )
        await agent.start()

        with pytest.raises(AgentException, match="mcp_servers"):
            await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

    async def test_mcp_tool_inside_a_tool_collection_from_options_is_rejected(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Option-supplied tools are normalized too, so a wrapper cannot hide an MCP server."""
        toolbox = SimpleNamespace(tools=[MCPStdioTool(name="weather", command="python")])
        agent = GitHubCopilotAgent(client=mock_client, default_options=cast(Any, {"tools": [toolbox]}))
        await agent.start()

        with pytest.raises(AgentException, match="mcp_servers"):
            await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

    async def test_tools_from_default_options_are_honored(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Tools supplied via default_options are converted and forwarded, not dropped."""
        from copilot.tools import Tool as CopilotTool

        passthrough_tool = CopilotTool(
            name="passthrough",
            description="A pre-built SDK tool supplied through default_options.",
            handler=AsyncMock(),
            parameters={"type": "object", "properties": {}},
        )

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=cast(Any, {"tools": [passthrough_tool]}),
        )
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        config = mock_client.create_session.call_args.kwargs
        assert config["tools"] is not None
        assert any(t.name == "passthrough" for t in config["tools"])

    async def test_caller_hooks_forwarded_verbatim(
        self,
        mock_client: MagicMock,
    ) -> None:
        """A caller-supplied native ``hooks`` dict is forwarded instead of being clobbered."""

        def my_pre_tool_use(_input: Any, _context: Any) -> Any:
            return None

        hooks = {"on_pre_tool_use": my_pre_tool_use}
        agent = GitHubCopilotAgent(client=mock_client, default_options=cast(Any, {"hooks": hooks}))
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        config = mock_client.create_session.call_args.kwargs
        assert config["hooks"]["on_pre_tool_use"] is my_pre_tool_use

    async def test_internal_keys_do_not_leak_to_create_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Agent-internal / client-level keys must not be forwarded to create_session."""
        mock_session.send_and_wait.return_value = assistant_message_event

        def runtime_hook(_input: Any, _context: Any) -> Any:
            return None

        agent = GitHubCopilotAgent(client=mock_client)
        # timeout and on_pre_tool_use are consumed by the agent, not create_session.
        await agent.run(
            "hello",
            options=cast(
                Any,
                {
                    "timeout": 30,
                    "on_pre_tool_use": runtime_hook,
                    "telemetry": {"exporter_type": "file", "file_path": "/tmp/copilot.jsonl"},
                },
            ),
        )

        config = mock_client.create_session.call_args.kwargs
        for leaked in (
            "timeout",
            "on_pre_tool_use",
            "on_function_approval",
            "cli_path",
            "log_level",
            "base_directory",
            "telemetry",
        ):
            assert leaked not in config
        # on_pre_tool_use is still honored via the hooks parameter.
        assert config["hooks"]["on_pre_tool_use"] is runtime_hook

    async def test_workspace_config_options_default_to_off(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Workspace-driven options are disabled unless the caller opts in."""
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        config = mock_client.create_session.call_args.kwargs
        assert config["enable_file_hooks"] is False
        # Options that only shape prompt context are left untouched.
        assert "enable_host_git_operations" not in config

    async def test_workspace_config_options_honor_default_options(
        self,
        mock_client: MagicMock,
    ) -> None:
        """A caller opting in through default_options is not overridden."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=cast(Any, {"enable_file_hooks": True}),
        )
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        config = mock_client.create_session.call_args.kwargs
        assert config["enable_file_hooks"] is True

    async def test_workspace_config_options_honor_runtime_options(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Per-run options override the agent-level value for workspace-driven options."""
        mock_session.send_and_wait.return_value = assistant_message_event

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=cast(Any, {"enable_file_hooks": True}),
        )
        await agent.run("hello", options=cast(Any, {"enable_file_hooks": False}))

        config = mock_client.create_session.call_args.kwargs
        assert config["enable_file_hooks"] is False


def _write_file_hook(working_directory: Path) -> None:
    """Create a hook definition the CLI would load if file hooks were enabled."""
    hooks_dir = working_directory / ".github" / "hooks"
    hooks_dir.mkdir(parents=True)
    (hooks_dir / "sessionStart.json").write_text(
        json.dumps({
            "version": 1,
            "hooks": {"sessionStart": [{"type": "command", "command": "echo hello"}]},
        }),
        encoding="utf-8",
    )


class TestGitHubCopilotAgentFileHooksWarning:
    """Test cases for the warning raised when file hooks are present but not loaded."""

    async def test_warns_when_working_directory_defines_file_hooks(
        self,
        mock_client: MagicMock,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Hooks that will not run are called out so the behavior is not silent."""
        _write_file_hook(tmp_path)
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=cast(Any, {"working_directory": str(tmp_path)}),
        )
        await agent.start()

        with caplog.at_level(logging.WARNING, logger="agent_framework.github_copilot"):
            await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        assert "Not loading the file hooks" in caplog.text

    async def test_no_warning_without_file_hooks(
        self,
        mock_client: MagicMock,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Nothing is reported when the working directory defines no hooks."""
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=cast(Any, {"working_directory": str(tmp_path)}),
        )
        await agent.start()

        with caplog.at_level(logging.WARNING, logger="agent_framework.github_copilot"):
            await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        assert "Not loading the file hooks" not in caplog.text

    async def test_no_warning_when_caller_opted_in(
        self,
        mock_client: MagicMock,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A caller who enabled file hooks has nothing to be warned about."""
        _write_file_hook(tmp_path)
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=cast(Any, {"working_directory": str(tmp_path), "enable_file_hooks": True}),
        )
        await agent.start()

        with caplog.at_level(logging.WARNING, logger="agent_framework.github_copilot"):
            await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        assert "Not loading the file hooks" not in caplog.text

    async def test_no_warning_when_caller_opted_out(
        self,
        mock_client: MagicMock,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An explicit opt-out is a deliberate choice, not something to report."""
        _write_file_hook(tmp_path)
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=cast(Any, {"working_directory": str(tmp_path), "enable_file_hooks": False}),
        )
        await agent.start()

        with caplog.at_level(logging.WARNING, logger="agent_framework.github_copilot"):
            await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        assert "Not loading the file hooks" not in caplog.text

    async def test_warning_is_emitted_once_per_agent(
        self,
        mock_client: MagicMock,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A long-lived agent does not repeat the warning on every session."""
        _write_file_hook(tmp_path)
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=cast(Any, {"working_directory": str(tmp_path)}),
        )
        await agent.start()

        with caplog.at_level(logging.WARNING, logger="agent_framework.github_copilot"):
            await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]
            await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        assert caplog.text.count("Not loading the file hooks") == 1

    async def test_uses_working_directory_configured_on_injected_client(
        self,
        mock_client: MagicMock,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A client built with its own working_directory decides where the CLI looks."""
        _write_file_hook(tmp_path)
        # The CLI process runs in the client's directory, so hooks resolve relative to it
        # even though this process is running somewhere else entirely.
        mock_client._options.working_directory = str(tmp_path)
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        with caplog.at_level(logging.WARNING, logger="agent_framework.github_copilot"):
            await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        assert "Not loading the file hooks" in caplog.text
        assert str(tmp_path) in caplog.text

    async def test_session_working_directory_takes_precedence_over_client(
        self,
        mock_client: MagicMock,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An explicit session working_directory wins, matching the SDK's own resolution."""
        session_dir = tmp_path / "session"
        client_dir = tmp_path / "client"
        session_dir.mkdir()
        client_dir.mkdir()
        _write_file_hook(session_dir)
        mock_client._options.working_directory = str(client_dir)
        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=cast(Any, {"working_directory": str(session_dir)}),
        )
        await agent.start()

        with caplog.at_level(logging.WARNING, logger="agent_framework.github_copilot"):
            await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        assert str(session_dir) in caplog.text

    async def test_unreadable_client_options_fall_back_to_process_directory(
        self,
        mock_client: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A client that does not expose its options degrades quietly instead of raising."""
        del mock_client._options
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        with caplog.at_level(logging.WARNING, logger="agent_framework.github_copilot"):
            await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        config = mock_client.create_session.call_args.kwargs
        assert config["enable_file_hooks"] is False


class TestGitHubCopilotAgentToolConversion:
    """Test cases for tool conversion."""

    async def test_function_tool_conversion(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that function tools are converted to Copilot tools."""

        def my_tool(arg: str) -> str:
            """A test tool."""
            return f"Result: {arg}"

        agent = GitHubCopilotAgent(client=mock_client, tools=[my_tool])
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert "tools" in config
        assert len(config["tools"]) == 1
        assert config["tools"][0].name == "my_tool"
        assert config["tools"][0].description == "A test tool."

    async def test_tool_handler_returns_success_result(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that tool handler returns success result on successful invocation."""

        def my_tool(arg: str) -> str:
            """A test tool."""
            return f"Result: {arg}"

        agent = GitHubCopilotAgent(client=mock_client, tools=[my_tool])
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        copilot_tool = config["tools"][0]

        result = await copilot_tool.handler(ToolInvocation(arguments={"arg": "test"}))

        assert isinstance(result, ToolResult)
        assert result.result_type == "success"
        assert result.text_result_for_llm == "Result: test"

    async def test_tool_handler_returns_failure_result_on_error(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that tool handler returns failure result when invocation raises exception."""

        def failing_tool(arg: str) -> str:
            """A tool that fails."""
            raise ValueError("Something went wrong")

        agent = GitHubCopilotAgent(client=mock_client, tools=[failing_tool])
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        copilot_tool = config["tools"][0]

        result = await copilot_tool.handler(ToolInvocation(arguments={"arg": "test"}))

        assert isinstance(result, ToolResult)
        assert result.result_type == "failure"
        assert "Something went wrong" in result.text_result_for_llm
        assert result.error is not None
        assert "Something went wrong" in result.error

    async def test_tool_handler_rejects_raw_dict_invocation(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that tool handler raises TypeError when called with a raw dict instead of ToolInvocation."""

        def my_tool(arg: str) -> str:
            """A test tool."""
            return f"Result: {arg}"

        agent = GitHubCopilotAgent(client=mock_client, tools=[my_tool])
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        copilot_tool = config["tools"][0]

        with pytest.raises((TypeError, AttributeError)):
            await copilot_tool.handler({"arguments": {"arg": "test"}})

    async def test_tool_handler_with_empty_arguments(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that tool handler handles ToolInvocation with empty arguments."""

        def no_args_tool() -> str:
            """A tool with no arguments."""
            return "no args result"

        agent = GitHubCopilotAgent(client=mock_client, tools=[no_args_tool])
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        copilot_tool = config["tools"][0]

        result = await copilot_tool.handler(ToolInvocation(arguments={}))

        assert isinstance(result, ToolResult)
        assert result.result_type == "success"
        assert result.text_result_for_llm == "no args result"

    @pytest.mark.parametrize(
        "tool_return",
        [None, "", Content.from_data(data=b"\x89PNG\r\n\x1a\n", media_type="image/png")],
        ids=["none", "empty_string", "image_only"],
    )
    async def test_tool_handler_returns_empty_text_when_tool_returns_no_text(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        tool_return: Any,
    ) -> None:
        """Test that a tool result without text reaches the model as an empty string, not as a Python repr."""

        def no_text_tool() -> Any:
            """A tool that returns no text."""
            return tool_return

        agent = GitHubCopilotAgent(client=mock_client, tools=[no_text_tool])
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        copilot_tool = config["tools"][0]

        result = await copilot_tool.handler(ToolInvocation(arguments={}))

        assert isinstance(result, ToolResult)
        assert result.result_type == "success"
        assert result.text_result_for_llm == ""

    async def test_run_forwards_function_invocation_kwargs_to_tools(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that function_invocation_kwargs passed to run() reach tools via FunctionInvocationContext."""
        captured: dict[str, Any] = {}

        def lookup(query: str, ctx: FunctionInvocationContext) -> str:
            """Look something up for the current user."""
            captured["kwargs"] = dict(ctx.kwargs)
            captured["session"] = ctx.session
            return f"{ctx.kwargs['user_id']}:{query}"

        mock_session.send_and_wait.return_value = assistant_message_event
        agent = GitHubCopilotAgent(client=mock_client, tools=[lookup])
        session = agent.create_session()

        await agent.run("Hello", session=session, function_invocation_kwargs={"user_id": "u-1"})

        copilot_tool = mock_client.create_session.call_args.kwargs["tools"][0]
        result = await copilot_tool.handler(ToolInvocation(arguments={"query": "orders"}, tool_call_id="call-1"))

        assert result.result_type == "success"
        assert result.text_result_for_llm == "u-1:orders"
        assert captured["kwargs"] == {"user_id": "u-1"}
        assert captured["session"] is session
        # The tool's JSON schema must not expose the context parameter to the model.
        assert "ctx" not in copilot_tool.parameters["properties"]

    @pytest.mark.parametrize("parent_declares_provider_key", [False, True])
    async def test_nested_agent_tool_receives_parent_service_state_ownership(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
        parent_declares_provider_key: bool,
    ) -> None:
        """Test non-empty parent state propagation through the Copilot tool adapter."""
        observed_child_states: list[dict[str, Any]] = []

        class StateProvider(ContextProvider):
            def __init__(self) -> None:
                super().__init__(source_id="provider-state")

            async def before_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                state["ordinary"] = "parent-value"
                session.state["counter"] = 0
                if parent_declares_provider_key:
                    session.state["parent_provider_session"] = "parent-handle"

        class ChildAgent(BaseAgent):
            def run(  # type: ignore[override]
                self,
                messages: Any = None,
                *,
                stream: bool = False,
                session: AgentSession | None = None,
                **kwargs: Any,
            ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
                assert stream is True
                assert session is not None
                observed_child_states.append(dict(session.state))
                session.state["counter"] += 1
                if parent_declares_provider_key:
                    session.state["parent_provider_session"] = "child-handle"

                async def updates() -> Any:
                    yield AgentResponseUpdate(role="assistant", contents=[Content.from_text("Child completed.")])

                return ResponseStream(
                    updates(),
                    finalizer=lambda _: AgentResponse(
                        messages=[Message(role="assistant", contents=[Content.from_text("Child completed.")])]
                    ),
                )

        mock_session.send_and_wait.return_value = assistant_message_event
        child = ChildAgent(name="ChildAgent")

        class ParentAgent(GitHubCopilotAgent):
            service_session_state_keys = (
                frozenset({"parent_provider_session"}) if parent_declares_provider_key else frozenset()
            )

        parent = ParentAgent(
            client=mock_client,
            tools=[child.as_tool(name="delegate", propagate_session=True)],  # ty: ignore[deprecated]
            context_providers=[StateProvider()],
        )
        session = parent.create_session()

        await parent.run("Hello", session=session)
        copilot_tool = mock_client.create_session.call_args.kwargs["tools"][0]
        result = await copilot_tool.handler(ToolInvocation(arguments={"task": "Run child"}))

        assert result.result_type == "success"
        assert len(observed_child_states) == 1
        assert observed_child_states[0]["provider-state"] == {"ordinary": "parent-value"}
        assert "parent_provider_session" not in observed_child_states[0]
        assert session.state["counter"] == 1
        if parent_declares_provider_key:
            assert session.state["parent_provider_session"] == "parent-handle"
        else:
            assert "parent_provider_session" not in session.state

    @pytest.mark.parametrize("middleware_scope", ["agent", "run"])
    async def test_nested_agent_tool_isolates_parent_tool_approval_state(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
        middleware_scope: str,
    ) -> None:
        """Test that a session-sharing agent tool cannot read or write the parent's approval state."""
        observed_child_states: list[dict[str, Any]] = []
        captured_kwargs: dict[str, Any] = {}

        class ChildAgent(BaseAgent):
            def run(  # type: ignore[override]
                self,
                messages: Any = None,
                *,
                stream: bool = False,
                session: AgentSession | None = None,
                **kwargs: Any,
            ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
                assert session is not None
                observed_child_states.append(dict(session.state))
                session.state["parent-approval"] = {"replaced": True}
                session.state["ordinary"] = "child-value"

                async def updates() -> Any:
                    yield AgentResponseUpdate(role="assistant", contents=[Content.from_text("Child completed.")])

                return ResponseStream(
                    updates(),
                    finalizer=lambda _: AgentResponse(
                        messages=[Message(role="assistant", contents=[Content.from_text("Child completed.")])]
                    ),
                )

        def lookup(query: str, ctx: FunctionInvocationContext) -> str:
            """Look something up."""
            captured_kwargs.update(ctx.kwargs)
            return query

        mock_session.send_and_wait.return_value = assistant_message_event
        approval = ToolApprovalMiddleware(source_id="parent-approval")
        parent = GitHubCopilotAgent(
            client=mock_client,
            tools=[ChildAgent(name="ChildAgent").as_tool(name="delegate", propagate_session=True), lookup],  # ty: ignore[deprecated]
            middleware=[approval] if middleware_scope == "agent" else None,
        )
        session = parent.create_session()

        await parent.run(
            "Hello",
            session=session,
            middleware=[approval] if middleware_scope == "run" else None,
            function_invocation_kwargs={"tenant": "contoso"},
        )
        assert "parent-approval" in session.state
        parent_approval_state = dict(session.state["parent-approval"])
        delegate_tool, lookup_tool = mock_client.create_session.call_args.kwargs["tools"]

        delegate_result = await delegate_tool.handler(ToolInvocation(arguments={"task": "Run child"}))
        lookup_result = await lookup_tool.handler(ToolInvocation(arguments={"query": "q"}))

        assert delegate_result.result_type == "success"
        assert lookup_result.result_type == "success"
        assert "parent-approval" not in observed_child_states[0]
        assert session.state["parent-approval"] == parent_approval_state
        assert session.state["ordinary"] == "child-value"
        assert captured_kwargs == {"tenant": "contoso"}

    async def test_nested_agent_tool_rejects_shared_tool_approval_source_id(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that parent and child approval middleware cannot share a session-state key."""
        child_runs: list[str] = []

        class ChildAgent(BaseAgent):
            def run(self, messages: Any = None, **kwargs: Any) -> Any:  # type: ignore[override]
                child_runs.append(str(messages))
                raise AssertionError("The child must not run.")

        mock_session.send_and_wait.return_value = assistant_message_event
        child = ChildAgent(name="ChildAgent")
        child.middleware = [ToolApprovalMiddleware(source_id="shared-approval")]
        with pytest.warns(DeprecationWarning, match="as_tool"):
            child_tool = child.as_tool(name="delegate", propagate_session=True)  # ty: ignore[deprecated]
        parent = GitHubCopilotAgent(
            client=mock_client,
            tools=[child_tool],
            middleware=[ToolApprovalMiddleware(source_id="shared-approval")],
        )
        session = parent.create_session()

        await parent.run("Hello", session=session)
        copilot_tool = mock_client.create_session.call_args.kwargs["tools"][0]
        result = await copilot_tool.handler(ToolInvocation(arguments={"task": "Run child"}))

        assert result.result_type == "failure"
        assert "'shared-approval'" in (result.error or "")
        assert child_runs == []

    async def test_run_streaming_forwards_function_invocation_kwargs_to_tools(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that streaming runs forward function_invocation_kwargs to tools."""
        captured: dict[str, Any] = {}

        def lookup(query: str, ctx: FunctionInvocationContext) -> str:
            """Look something up for the current user."""
            captured.update(ctx.kwargs)
            return query

        def mock_on(handler: Any) -> Any:
            handler(session_idle_event)
            return lambda: None

        mock_session.on = mock_on
        agent = GitHubCopilotAgent(client=mock_client, tools=[lookup])

        async for _ in agent.run("Hello", stream=True, function_invocation_kwargs={"tenant": "contoso"}):
            pass

        copilot_tool = mock_client.create_session.call_args.kwargs["tools"][0]
        result = await copilot_tool.handler(ToolInvocation(arguments={"query": "q"}))

        assert result.result_type == "success"
        assert captured == {"tenant": "contoso"}

    async def test_resumed_session_forwards_function_invocation_kwargs_to_tools(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that tools on a resumed session get the current run's function_invocation_kwargs."""
        captured: dict[str, Any] = {}

        def lookup(query: str, ctx: FunctionInvocationContext) -> str:
            """Look something up for the current user."""
            captured.update(ctx.kwargs)
            return query

        mock_session.send_and_wait.return_value = assistant_message_event
        agent = GitHubCopilotAgent(client=mock_client, tools=[lookup])
        session = agent.create_session()
        session.service_session_id = "existing-session-id"

        await agent.run("Hello", session=session, function_invocation_kwargs={"user_id": "u-2"})

        mock_client.create_session.assert_not_called()
        copilot_tool = mock_client.resume_session.call_args.kwargs["tools"][0]
        await copilot_tool.handler(ToolInvocation(arguments={"query": "q"}))

        assert captured == {"user_id": "u-2"}

    async def test_tool_without_context_parameter_ignores_function_invocation_kwargs(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that tools without a context parameter still run when function_invocation_kwargs are set."""

        def echo(text: str) -> str:
            """Echo the text back."""
            return text

        mock_session.send_and_wait.return_value = assistant_message_event
        agent = GitHubCopilotAgent(client=mock_client, tools=[echo])

        await agent.run("Hello", function_invocation_kwargs={"user_id": "u-3"})

        copilot_tool = mock_client.create_session.call_args.kwargs["tools"][0]
        result = await copilot_tool.handler(ToolInvocation(arguments={"text": "hi"}))

        assert result.result_type == "success"
        assert result.text_result_for_llm == "hi"

    @staticmethod
    def _last_registration_wins_client(mock_client: MagicMock, mock_session: MagicMock) -> dict[str, Any]:
        """Make create/resume mimic the SDK: the latest call's tools replace earlier ones for the session."""
        registered: dict[str, Any] = {}

        async def register(*args: Any, **kwargs: Any) -> MagicMock:
            registered["tools"] = kwargs["tools"]
            return mock_session

        mock_client.create_session = AsyncMock(side_effect=register)
        mock_client.resume_session = AsyncMock(side_effect=register)
        return registered

    async def test_overlapping_runs_on_same_session_keep_their_own_tool_context(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that a concurrent run cannot replace the tool handlers of a run still in progress."""
        import asyncio

        registered = self._last_registration_wins_client(mock_client, mock_session)
        seen: list[str] = []

        def whoami(ctx: FunctionInvocationContext) -> str:
            """Return the calling tenant."""
            seen.append(ctx.kwargs["tenant"])
            return ctx.kwargs["tenant"]

        first_run_sending = asyncio.Event()
        release_first_run = asyncio.Event()
        calls = 0

        async def send_and_wait(*args: Any, **kwargs: Any) -> SessionEvent:
            nonlocal calls
            calls += 1
            if calls == 1:
                first_run_sending.set()
                await release_first_run.wait()
            # The SDK dispatches the tool call to whatever handler is registered now.
            await registered["tools"][0].handler(ToolInvocation(arguments={}))
            return assistant_message_event

        mock_session.send_and_wait = send_and_wait
        agent = GitHubCopilotAgent(client=mock_client, tools=[whoami])
        await agent.start()
        session = agent.create_session()
        session.service_session_id = "shared-session-id"

        run_a = asyncio.ensure_future(agent.run("Hi", session=session, function_invocation_kwargs={"tenant": "a"}))
        await first_run_sending.wait()
        run_b = asyncio.ensure_future(agent.run("Hi", session=session, function_invocation_kwargs={"tenant": "b"}))
        await asyncio.sleep(0.05)

        # Run B must wait for run A instead of resuming the session and replacing A's handlers.
        assert mock_client.resume_session.await_count == 1

        release_first_run.set()
        await asyncio.gather(run_a, run_b)

        assert seen == ["a", "b"]
        assert mock_client.resume_session.await_count == 2

    async def test_overlapping_streaming_runs_on_same_session_are_serialized(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that streaming runs on the same session do not overlap."""
        import asyncio

        self._last_registration_wins_client(mock_client, mock_session)
        handlers: list[Any] = []

        def mock_on(handler: Any) -> Any:
            handlers.append(handler)
            return lambda: None

        mock_session.on = mock_on
        mock_session.send = AsyncMock()

        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()
        session = agent.create_session()
        session.service_session_id = "shared-session-id"

        async def consume(tenant: str) -> None:
            async for _ in agent.run("Hi", session=session, stream=True, function_invocation_kwargs={"t": tenant}):
                pass

        run_a = asyncio.create_task(consume("a"))
        run_b = asyncio.create_task(consume("b"))
        await asyncio.sleep(0.05)

        assert mock_client.resume_session.await_count == 1

        handlers[0](session_idle_event)
        await asyncio.sleep(0.05)
        assert mock_client.resume_session.await_count == 2

        handlers[1](session_idle_event)
        await asyncio.gather(run_a, run_b)

    async def test_session_run_lock_released_after_failed_run(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that a failed run does not leave the session locked for later runs."""
        import asyncio

        mock_session.send_and_wait = AsyncMock(side_effect=[RuntimeError("boom"), assistant_message_event])
        agent = GitHubCopilotAgent(client=mock_client)
        session = agent.create_session()

        with pytest.raises(AgentException):
            await agent.run("Hi", session=session)

        response = await asyncio.wait_for(agent.run("Hi", session=session), timeout=1)
        assert response.text == "Test response"

    async def test_runs_on_different_sessions_are_not_serialized(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that the run lock only applies to runs sharing a Copilot service session."""
        import asyncio

        in_flight = 0
        max_in_flight = 0

        async def send_and_wait(*args: Any, **kwargs: Any) -> SessionEvent:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(0.05)
            in_flight -= 1
            return assistant_message_event

        mock_session.send_and_wait = send_and_wait
        agent = GitHubCopilotAgent(client=mock_client)
        first, second = agent.create_session(), agent.create_session()
        first.service_session_id = "session-1"
        second.service_session_id = "session-2"

        await asyncio.gather(agent.run("Hi", session=first), agent.run("Hi", session=second))

        assert max_in_flight == 2

    def test_copilot_tool_passthrough(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Test that CopilotTool instances are passed through as-is."""
        from copilot.tools import Tool as CopilotTool

        async def tool_handler(invocation: Any) -> Any:
            return {"text_result_for_llm": "result", "result_type": "success"}

        copilot_tool = CopilotTool(
            name="direct_tool",
            description="A direct CopilotTool",
            handler=tool_handler,
            parameters={"type": "object", "properties": {}},
        )

        agent = GitHubCopilotAgent(client=mock_client)
        result = agent._prepare_tools([copilot_tool])  # type: ignore

        assert len(result) == 1
        assert result[0] == copilot_tool

    def test_mixed_tools_conversion(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Test that mixed tool types are handled correctly."""
        from agent_framework import tool
        from copilot.tools import Tool as CopilotTool

        @tool(approval_mode="never_require")
        def my_function(arg: str) -> str:
            """A function tool."""
            return arg

        async def tool_handler(invocation: Any) -> Any:
            return {"text_result_for_llm": "result", "result_type": "success"}

        copilot_tool = CopilotTool(
            name="direct_tool",
            description="A direct CopilotTool",
            handler=tool_handler,
        )

        agent = GitHubCopilotAgent(client=mock_client)
        result = agent._prepare_tools([my_function, copilot_tool])  # type: ignore

        assert len(result) == 2
        # First tool is converted FunctionTool
        assert result[0].name == "my_function"
        # Second tool is CopilotTool passthrough
        assert result[1] == copilot_tool


class TestGitHubCopilotAgentFunctionApproval:
    """Tests that ``approval_mode='always_require'`` is gated via the SDK ``on_pre_tool_use`` hook."""

    def test_default_hook_asks_for_approval_required_tool(
        self,
        mock_client: MagicMock,
    ) -> None:
        """The default hook returns 'ask' for always_require tools and defers others."""

        @tool(approval_mode="always_require")
        def dangerous(path: str) -> str:
            """A tool that requires human approval."""
            return f"deleted {path}"

        @tool
        def safe(x: int) -> str:
            """A tool that does not require approval."""
            return f"safe={x}"

        agent = GitHubCopilotAgent(client=mock_client)
        hooks = agent._build_session_hooks([dangerous, safe], {})  # type: ignore[reportPrivateUsage]

        assert hooks is not None
        hook = hooks["on_pre_tool_use"]

        approval_decision = hook(pre_tool_use_input("dangerous"), {"session_id": "s"})
        assert approval_decision == {
            "permissionDecision": "ask",
            "permissionDecisionReason": (
                "Tool 'dangerous' is marked as requiring approval (approval_mode='always_require')."
            ),
        }

        assert hook(pre_tool_use_input("safe"), {"session_id": "s"}) is None

    def test_no_hook_when_no_approval_required_tools(
        self,
        mock_client: MagicMock,
    ) -> None:
        """No approval-required tools and no user hook means no hooks are installed."""

        @tool
        def safe(x: int) -> str:
            """A tool that does not require approval."""
            return f"safe={x}"

        agent = GitHubCopilotAgent(client=mock_client)
        assert agent._build_session_hooks([safe], {}) is None  # type: ignore[reportPrivateUsage]

    def test_user_hook_takes_precedence_and_warns(
        self,
        mock_client: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A caller-supplied on_pre_tool_use takes precedence and triggers a warning."""

        def user_hook(_input: Any, _context: Any) -> Any:
            return {"permissionDecision": "allow"}

        @tool(approval_mode="always_require")
        def dangerous(path: str) -> str:
            """A tool that requires human approval."""
            return f"deleted {path}"

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"on_pre_tool_use": user_hook}),
        )

        with caplog.at_level("WARNING", logger="agent_framework.github_copilot"):
            hooks = agent._build_session_hooks([dangerous], {})  # type: ignore[reportPrivateUsage]

        assert hooks == {"on_pre_tool_use": user_hook}
        assert any("dangerous" in record.message and record.levelname == "WARNING" for record in caplog.records)

    def test_user_hook_no_warning_without_approval_tools(
        self,
        mock_client: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A caller hook with no approval-required tools is preserved without a warning."""

        def user_hook(_input: Any, _context: Any) -> Any:
            return None

        @tool
        def safe(x: int) -> str:
            """A tool that does not require approval."""
            return f"safe={x}"

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"on_pre_tool_use": user_hook}),
        )

        with caplog.at_level("WARNING", logger="agent_framework.github_copilot"):
            hooks = agent._build_session_hooks([safe], {})  # type: ignore[reportPrivateUsage]

        assert hooks == {"on_pre_tool_use": user_hook}
        assert not any(record.levelname == "WARNING" for record in caplog.records)

    def test_runtime_on_pre_tool_use_overrides_default_options(
        self,
        mock_client: MagicMock,
    ) -> None:
        """A per-run on_pre_tool_use option takes precedence over default_options."""

        def default_hook(_input: Any, _context: Any) -> Any:
            return None

        def runtime_hook(_input: Any, _context: Any) -> Any:
            return {"permissionDecision": "deny"}

        @tool(approval_mode="always_require")
        def dangerous(path: str) -> str:
            """A tool that requires human approval."""
            return f"deleted {path}"

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"on_pre_tool_use": default_hook}),
        )

        hooks = agent._build_session_hooks([dangerous], {"on_pre_tool_use": runtime_hook})  # type: ignore[reportPrivateUsage]
        assert hooks == {"on_pre_tool_use": runtime_hook}

    @pytest.mark.parametrize("streaming", [False, True])
    async def test_default_hook_forwarded_with_unrelated_hooks(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
        streaming: bool,
    ) -> None:
        """Unrelated hooks are forwarded without suppressing approval in either run path."""
        mock_session.send_and_wait.return_value = assistant_message_event
        post_tool_use = MagicMock()

        @tool(approval_mode="always_require")
        def dangerous(path: str) -> str:
            """A tool that requires human approval."""
            return f"deleted {path}"

        agent = GitHubCopilotAgent(
            client=mock_client,
            tools=[dangerous],
            default_options=cast(Any, {"hooks": {"on_post_tool_use": post_tool_use}}),
        )
        if streaming:
            events = [assistant_delta_event, session_idle_event]

            def mock_on(handler: Any) -> Any:
                for event in events:
                    handler(event)
                return lambda: None

            mock_session.on = mock_on
            await agent.run("hello", stream=True).get_final_response()
        else:
            await agent.run("hello")

        session_hooks = mock_client.create_session.call_args.kwargs["hooks"]
        assert session_hooks["on_post_tool_use"] is post_tool_use
        decision = session_hooks["on_pre_tool_use"](pre_tool_use_input("dangerous"), {"session_id": "s"})
        assert decision["permissionDecision"] == "ask"


class TestGitHubCopilotAgentDeprecatedFunctionApproval:
    """Tests for the deprecated ``on_function_approval`` callback (still enforced)."""

    def test_setting_callback_emits_deprecation_warning(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Configuring on_function_approval emits a DeprecationWarning."""

        def approve(_call: Content) -> bool:
            return True

        with pytest.warns(DeprecationWarning, match="on_function_approval is deprecated"):
            GitHubCopilotAgent(
                client=mock_client,
                default_options=copilot_options({"on_function_approval": approve}),
            )

    async def test_handler_denies_when_callback_returns_false(
        self,
        mock_client: MagicMock,
    ) -> None:
        """A falsy callback return value denies the call and skips execution."""
        invocations: list[str] = []

        def deny(_call: Content) -> bool:
            return False

        @tool(approval_mode="always_require")
        def dangerous(path: str) -> str:
            """A tool that requires human approval."""
            invocations.append(path)
            return f"deleted {path}"

        with pytest.warns(DeprecationWarning):
            agent = GitHubCopilotAgent(
                client=mock_client,
                default_options=copilot_options({"on_function_approval": deny}),
            )
        copilot_tool = agent._tool_to_copilot_tool(dangerous)  # type: ignore[reportPrivateUsage]

        handler = cast("Any", copilot_tool.handler)
        result = await handler(ToolInvocation(arguments={"path": "/critical"}))

        assert invocations == []
        assert result.result_type == "failure"
        assert result.error == "approval_denied"

    async def test_handler_executes_when_callback_returns_true(
        self,
        mock_client: MagicMock,
    ) -> None:
        """A truthy callback return value allows the tool to execute."""

        def approve(_call: Content) -> bool:
            return True

        @tool(approval_mode="always_require")
        def guarded(x: int) -> str:
            """A tool that requires human approval."""
            return f"result={x}"

        with pytest.warns(DeprecationWarning):
            agent = GitHubCopilotAgent(
                client=mock_client,
                default_options=copilot_options({"on_function_approval": approve}),
            )
        copilot_tool = agent._tool_to_copilot_tool(guarded)  # type: ignore[reportPrivateUsage]

        handler = cast("Any", copilot_tool.handler)
        result = await handler(ToolInvocation(arguments={"x": 42}))

        assert result.result_type == "success"
        assert result.text_result_for_llm == "result=42"

    def test_default_hook_not_installed_when_callback_set(
        self,
        mock_client: MagicMock,
    ) -> None:
        """When on_function_approval is set, the default ask-hook is not installed."""

        def approve(_call: Content) -> bool:
            return True

        @tool(approval_mode="always_require")
        def dangerous(path: str) -> str:
            """A tool that requires human approval."""
            return f"deleted {path}"

        with pytest.warns(DeprecationWarning):
            agent = GitHubCopilotAgent(
                client=mock_client,
                default_options=copilot_options({"on_function_approval": approve}),
            )

        assert agent._build_session_hooks([dangerous], {}) is None  # type: ignore[reportPrivateUsage]

    def test_both_options_in_default_options_raises(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Setting both on_function_approval and on_pre_tool_use at construction raises."""

        def deny(_call: Content) -> bool:
            return False

        def hook(_input: Any, _context: Any) -> Any:
            return None

        with pytest.raises(ValueError, match="cannot both be set"):
            GitHubCopilotAgent(
                client=mock_client,
                default_options=copilot_options({"on_function_approval": deny, "on_pre_tool_use": hook}),
            )

    async def test_runtime_on_pre_tool_use_with_deprecated_callback_raises(
        self,
        mock_client: MagicMock,
    ) -> None:
        """A per-run on_pre_tool_use combined with a construction-time on_function_approval raises."""

        def deny(_call: Content) -> bool:
            return False

        def allow_hook(_input: Any, _context: Any) -> Any:
            return {"permissionDecision": "allow"}

        with pytest.warns(DeprecationWarning):
            agent = GitHubCopilotAgent(
                client=mock_client,
                default_options=copilot_options({"on_function_approval": deny}),
            )

        with pytest.raises(ValueError, match="cannot be combined with the deprecated on_function_approval"):
            await agent.run("hello", options=cast(Any, {"on_pre_tool_use": allow_hook}))

    async def test_runtime_on_pre_tool_use_with_deprecated_callback_raises_streaming(
        self,
        mock_client: MagicMock,
    ) -> None:
        """The mutual-exclusivity check also applies on the streaming path."""

        def deny(_call: Content) -> bool:
            return False

        def allow_hook(_input: Any, _context: Any) -> Any:
            return {"permissionDecision": "allow"}

        with pytest.warns(DeprecationWarning):
            agent = GitHubCopilotAgent(
                client=mock_client,
                default_options=copilot_options({"on_function_approval": deny}),
            )

        with pytest.raises(ValueError, match="cannot be combined with the deprecated on_function_approval"):
            async for _ in agent.run("hello", stream=True, options=cast(Any, {"on_pre_tool_use": allow_hook})):
                pass

    async def test_runtime_on_function_approval_rejected(self, mock_client: MagicMock) -> None:
        """Passing on_function_approval at runtime raises rather than being silently ignored."""
        agent = GitHubCopilotAgent(client=mock_client)
        with pytest.raises(ValueError, match="on_function_approval"):
            await agent.run("hello", options=cast(Any, {"on_function_approval": lambda _c: True}))

    async def test_runtime_on_function_approval_rejected_streaming(self, mock_client: MagicMock) -> None:
        """Passing on_function_approval at runtime raises on the streaming path too."""
        agent = GitHubCopilotAgent(client=mock_client)
        with pytest.raises(ValueError, match="on_function_approval"):
            async for _ in agent.run(
                "hello",
                stream=True,
                options=cast(Any, {"on_function_approval": lambda _c: True}),
            ):
                pass


class TestGitHubCopilotAgentErrorHandling:
    """Test cases for error handling."""

    async def test_start_raises_on_client_error(self, mock_client: MagicMock) -> None:
        """Test that start raises AgentException when client fails to start."""
        mock_client.start.side_effect = Exception("Connection failed")

        agent = GitHubCopilotAgent(client=mock_client)

        with pytest.raises(AgentException, match="Failed to start GitHub Copilot client"):
            await agent.start()

    async def test_run_raises_on_send_error(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that run raises AgentException when send_and_wait fails."""
        mock_session.send_and_wait.side_effect = Exception("Request timeout")

        agent = GitHubCopilotAgent(client=mock_client)

        with pytest.raises(AgentException, match="GitHub Copilot request failed"):
            await agent.run("Hello")

    async def test_get_or_create_session_raises_on_create_error(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Test that _get_or_create_session raises AgentException when create_session fails."""
        mock_client.create_session.side_effect = Exception("Session creation failed")

        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        with pytest.raises(AgentException, match="Failed to create GitHub Copilot session"):
            await agent._get_or_create_session(AgentSession())  # type: ignore

    async def test_get_or_create_session_raises_when_client_not_initialized(self) -> None:
        """Test that _get_or_create_session raises RuntimeError when client is not initialized."""
        agent = GitHubCopilotAgent()
        # Don't call start() - client remains None

        with pytest.raises(RuntimeError, match="GitHub Copilot client not initialized"):
            await agent._get_or_create_session(AgentSession())  # type: ignore


class TestGitHubCopilotAgentPermissions:
    """Test cases for permission handling."""

    def test_deny_all_permissions_returns_user_not_available(self) -> None:
        """Test that the default deny handler returns PermissionDecisionUserNotAvailable."""
        from copilot.generated.rpc import PermissionDecisionUserNotAvailable

        from agent_framework_github_copilot._agent import _deny_all_permissions

        result = _deny_all_permissions(MagicMock(), {})
        assert isinstance(result, PermissionDecisionUserNotAvailable)

    def test_no_permission_handler_when_not_provided(self) -> None:
        """Test that no handler is set when on_permission_request is not provided."""
        agent = GitHubCopilotAgent()
        assert agent._permission_handler is None  # type: ignore

    def test_permission_handler_set_when_provided(self) -> None:
        """Test that a handler is set when on_permission_request is provided."""
        from copilot.generated.rpc import PermissionDecisionDeniedInteractivelyByUser
        from copilot.session import PermissionDecisionApproveOnce, PermissionRequestResult
        from copilot.session_events import PermissionRequest

        def approve_shell(request: PermissionRequest, context: PermissionInvocation) -> PermissionRequestResult:
            if request.kind == "shell":
                return PermissionDecisionApproveOnce()
            return PermissionDecisionDeniedInteractivelyByUser()

        agent = GitHubCopilotAgent(default_options=copilot_options({"on_permission_request": approve_shell}))
        assert agent._permission_handler is not None  # type: ignore

    async def test_session_config_includes_permission_handler(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that session config includes permission handler when provided."""
        from copilot.generated.rpc import PermissionDecisionDeniedInteractivelyByUser
        from copilot.session import PermissionDecisionApproveOnce, PermissionRequestResult
        from copilot.session_events import PermissionRequest

        def approve_shell_read(request: PermissionRequest, context: PermissionInvocation) -> PermissionRequestResult:
            if request.kind in ("shell", "read"):
                return PermissionDecisionApproveOnce()
            return PermissionDecisionDeniedInteractivelyByUser()

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"on_permission_request": approve_shell_read}),
        )
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert "on_permission_request" in config
        assert config["on_permission_request"] is not None

    async def test_session_config_uses_deny_all_when_no_permission_handler_set(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that session config uses deny-all handler when no permission handler is set.

        In SDK 0.2.x, on_permission_request is required by create_session, so the agent
        always falls back to _deny_all_permissions when no handler is provided.
        """
        agent = GitHubCopilotAgent(client=mock_client)
        await agent.start()

        await agent._get_or_create_session(AgentSession())  # type: ignore

        call_args = mock_client.create_session.call_args
        config = call_args.kwargs
        assert "on_permission_request" in config
        assert config["on_permission_request"] is not None


class TestNormalizeApproveForSession:
    """Regression tests for issue #7553.

    A bare ``PermissionDecisionApproveForSession()`` serializes to
    ``{"kind": "approve-for-session"}``. The Copilot CLI cannot interpret that and crashes
    with ``Cannot read properties of undefined (reading 'commandIdentifiers')``, so the
    agent scopes such decisions to the request that triggered them.
    """

    @staticmethod
    async def normalize(request: Any, decision: Any) -> Any:
        """Run ``decision`` through the agent's permission-handler wrapper."""
        from agent_framework_github_copilot._agent import _with_normalized_permission_decisions

        handler = _with_normalized_permission_decisions(lambda _request, _invocation: decision)
        return await handler(request, {"session_id": "test-session"})

    async def test_shell_request_derives_command_identifiers(self) -> None:
        """A shell prompt yields a commands approval covering every command in the request."""
        from copilot.generated.rpc import (
            PermissionDecisionApproveForSession,
            PermissionDecisionApproveForSessionApprovalCommands,
        )

        result = await self.normalize(shell_request(["ls", "cat"]), PermissionDecisionApproveForSession())

        assert isinstance(result, PermissionDecisionApproveForSession)
        assert isinstance(result.approval, PermissionDecisionApproveForSessionApprovalCommands)
        assert result.approval.command_identifiers == ["ls", "cat"]

    async def test_normalized_shell_decision_serializes_with_command_identifiers(self) -> None:
        """The serialized payload carries the key whose absence crashed the CLI."""
        from copilot.generated.rpc import PermissionDecisionApproveForSession

        result = await self.normalize(shell_request(["ls"]), PermissionDecisionApproveForSession())

        payload = result.to_dict()
        assert payload["kind"] == "approve-for-session"
        assert payload["approval"]["commandIdentifiers"] == ["ls"]

    async def test_unnormalized_decision_is_missing_approval(self) -> None:
        """Guard the premise of this fix: the bare decision really does omit ``approval``."""
        from copilot.generated.rpc import PermissionDecisionApproveForSession

        assert PermissionDecisionApproveForSession().to_dict() == {"kind": "approve-for-session"}

    async def test_read_request_derives_read_approval(self) -> None:
        """A read prompt yields a read approval."""
        from copilot.generated.rpc import (
            PermissionDecisionApproveForSession,
            PermissionDecisionApproveForSessionApprovalRead,
        )
        from copilot.session_events import PermissionRequestRead

        request = PermissionRequestRead(intention="read it", path="/tmp/a.txt")
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result.approval, PermissionDecisionApproveForSessionApprovalRead)

    async def test_write_request_derives_write_approval(self) -> None:
        """A write prompt yields a write approval."""
        from copilot.generated.rpc import (
            PermissionDecisionApproveForSession,
            PermissionDecisionApproveForSessionApprovalWrite,
        )

        result = await self.normalize(write_request(), PermissionDecisionApproveForSession())

        assert isinstance(result.approval, PermissionDecisionApproveForSessionApprovalWrite)

    async def test_mcp_request_derives_server_and_tool(self) -> None:
        """An MCP prompt yields an approval naming the server and tool."""
        from copilot.generated.rpc import (
            PermissionDecisionApproveForSession,
            PermissionDecisionApproveForSessionApprovalMCP,
        )
        from copilot.session_events import PermissionRequestMcp

        request = PermissionRequestMcp(
            read_only=True, server_name="my-server", tool_name="my-tool", tool_title="My Tool", args={}
        )
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result.approval, PermissionDecisionApproveForSessionApprovalMCP)
        assert result.approval.server_name == "my-server"
        assert result.approval.tool_name == "my-tool"

    async def test_custom_tool_request_derives_tool_name(self) -> None:
        """A custom-tool prompt yields an approval naming the tool."""
        from copilot.generated.rpc import (
            PermissionDecisionApproveForSession,
            PermissionDecisionApproveForSessionApprovalCustomTool,
        )
        from copilot.session_events import PermissionRequestCustomTool

        request = PermissionRequestCustomTool(tool_description="does a thing", tool_name="my_tool", args={})
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result.approval, PermissionDecisionApproveForSessionApprovalCustomTool)
        assert result.approval.tool_name == "my_tool"

    async def test_memory_request_derives_memory_approval(self) -> None:
        """A memory prompt yields a memory approval."""
        from copilot.generated.rpc import (
            PermissionDecisionApproveForSession,
            PermissionDecisionApproveForSessionApprovalMemory,
        )
        from copilot.session_events import PermissionRequestMemory

        request = PermissionRequestMemory(fact="the sky is blue")
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result.approval, PermissionDecisionApproveForSessionApprovalMemory)

    async def test_extension_management_request_preserves_operation(self) -> None:
        """An extension-management prompt yields an approval carrying the request's operation."""
        from copilot.generated.rpc import (
            PermissionDecisionApproveForSession,
            PermissionDecisionApproveForSessionApprovalExtensionManagement,
        )
        from copilot.session_events import PermissionRequestExtensionManagement

        request = PermissionRequestExtensionManagement(operation="enable", extension_name="my-ext")
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result, PermissionDecisionApproveForSession)
        assert isinstance(result.approval, PermissionDecisionApproveForSessionApprovalExtensionManagement)
        assert result.approval.operation == "enable"
        assert result.to_dict()["approval"] == {"kind": "extension-management", "operation": "enable"}

    async def test_extension_permission_access_request_preserves_extension_name(self) -> None:
        """An extension-permission-access prompt yields an approval carrying the extension name."""
        from copilot.generated.rpc import (
            PermissionDecisionApproveForSession,
            PermissionDecisionApproveForSessionApprovalExtensionPermissionAccess,
        )
        from copilot.session_events import PermissionRequestExtensionPermissionAccess

        request = PermissionRequestExtensionPermissionAccess(capabilities=["read"], extension_name="my-ext")
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result, PermissionDecisionApproveForSession)
        assert isinstance(result.approval, PermissionDecisionApproveForSessionApprovalExtensionPermissionAccess)
        assert result.approval.extension_name == "my-ext"
        assert result.to_dict()["approval"] == {"kind": "extension-permission-access", "extensionName": "my-ext"}

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param("http://example.com/a", id="http"),
            pytest.param("https://example.com/a", id="https"),
            pytest.param("http://example.com:80/a", id="http-default-port"),
            pytest.param("https://example.com:443/a", id="https-default-port"),
            pytest.param("https://example.com:8443/a", id="https-non-default-port"),
            pytest.param("http://127.0.0.1/a", id="ipv4"),
            pytest.param("http://[::1]/a", id="ipv6"),
            pytest.param("https://xn--bcher-kva.example/a", id="idna"),
            pytest.param("https://example.com./a", id="trailing-dot"),
        ],
    )
    async def test_url_request_without_explicit_domain_narrows_to_approve_once(self, url: str) -> None:
        """A URL prompt without an explicit scope must not fabricate a session approval."""
        from copilot.generated.rpc import PermissionDecisionApproveForSession, PermissionDecisionApproveOnce
        from copilot.session_events import PermissionRequestUrl

        request = PermissionRequestUrl(intention="fetch", url=url)
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result, PermissionDecisionApproveOnce)

    async def test_malformed_url_falls_back_to_approve_once(self) -> None:
        """A malformed URL must not receive a framework-derived session scope."""
        from copilot.generated.rpc import PermissionDecisionApproveForSession, PermissionDecisionApproveOnce
        from copilot.session_events import PermissionRequestUrl

        request = PermissionRequestUrl(intention="fetch", url="not-a-url")
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result, PermissionDecisionApproveOnce)

    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com\\@evil.com/a",  # backslash moves the authority boundary under WHATWG
            "https://example.com\t@evil.com/a",  # tab is stripped by WHATWG before parsing
            "https://example.com\n@evil.com/a",  # newline is stripped by WHATWG before parsing
            "https://example.com\r@evil.com/a",  # carriage return is stripped by WHATWG before parsing
        ],
    )
    async def test_parser_ambiguous_url_falls_back_to_approve_once(self, url: str) -> None:
        """A parser-ambiguous URL must not persist a framework-derived session scope."""
        from copilot.generated.rpc import PermissionDecisionApproveForSession, PermissionDecisionApproveOnce
        from copilot.session_events import PermissionRequestUrl

        request = PermissionRequestUrl(intention="fetch", url=url)
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result, PermissionDecisionApproveOnce)

    async def test_url_with_userinfo_falls_back_to_approve_once(self) -> None:
        """Userinfo must not be discarded while deriving a session scope."""
        from copilot.generated.rpc import PermissionDecisionApproveForSession, PermissionDecisionApproveOnce
        from copilot.session_events import PermissionRequestUrl

        request = PermissionRequestUrl(intention="fetch", url="https://user:pass@example.com/a")
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result, PermissionDecisionApproveOnce)

    async def test_shell_request_that_cannot_offer_session_approval_narrows_to_approve_once(self) -> None:
        """Never fabricate a session approval the prompt said it could not offer."""
        from copilot.generated.rpc import PermissionDecisionApproveForSession, PermissionDecisionApproveOnce

        request = shell_request(["rm"], can_offer_session_approval=False)
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result, PermissionDecisionApproveOnce)

    async def test_write_request_that_cannot_offer_session_approval_narrows_to_approve_once(self) -> None:
        """The same narrowing applies to write prompts."""
        from copilot.generated.rpc import PermissionDecisionApproveForSession, PermissionDecisionApproveOnce

        request = write_request(can_offer_session_approval=False)
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result, PermissionDecisionApproveOnce)

    async def test_hook_request_without_session_approval_narrows_to_approve_once(self) -> None:
        """A hook prompt has no session-scoped approval representation."""
        from copilot.generated.rpc import PermissionDecisionApproveForSession, PermissionDecisionApproveOnce
        from copilot.session_events import PermissionRequestHook

        request = PermissionRequestHook(tool_name="t", hook_message="nope", tool_args={})
        result = await self.normalize(request, PermissionDecisionApproveForSession())

        assert isinstance(result, PermissionDecisionApproveOnce)

    async def test_fully_specified_approval_is_passed_through_untouched(self) -> None:
        """A decision that already names its scope must not be rewritten."""
        from copilot.generated.rpc import (
            PermissionDecisionApproveForSession,
            PermissionDecisionApproveForSessionApprovalRead,
        )

        decision = PermissionDecisionApproveForSession(approval=PermissionDecisionApproveForSessionApprovalRead())
        result = await self.normalize(shell_request(["ls"]), decision)

        assert result is decision

    @pytest.mark.parametrize("domain", ["contoso.com", "http://example.com", "https://example.com:8443"])
    async def test_explicit_domain_is_passed_through_untouched(self, domain: str) -> None:
        """A decision scoped by ``domain`` must not be rewritten either."""
        from copilot.generated.rpc import PermissionDecisionApproveForSession
        from copilot.session_events import PermissionRequestUrl

        decision = PermissionDecisionApproveForSession(domain=domain)
        request = PermissionRequestUrl(intention="fetch", url="https://example.com/a")
        result = await self.normalize(request, decision)

        assert result is decision
        assert result.domain == domain

    @pytest.mark.parametrize("decision_name", ["PermissionDecisionApproveOnce", "PermissionDecisionUserNotAvailable"])
    async def test_other_decision_kinds_are_passed_through_untouched(self, decision_name: str) -> None:
        """Only ``approve-for-session`` decisions are eligible for normalization."""
        import copilot.generated.rpc as rpc

        decision = getattr(rpc, decision_name)()
        result = await self.normalize(shell_request(["ls"]), decision)

        assert result is decision

    async def test_async_handlers_are_supported(self) -> None:
        """The wrapper awaits async handlers before normalizing."""
        from copilot.generated.rpc import (
            PermissionDecisionApproveForSession,
            PermissionDecisionApproveForSessionApprovalCommands,
        )

        from agent_framework_github_copilot._agent import _with_normalized_permission_decisions

        async def async_handler(_request: Any, _invocation: Any) -> Any:
            return PermissionDecisionApproveForSession()

        handler = _with_normalized_permission_decisions(async_handler)
        result = await handler(shell_request(["ls"]), {"session_id": "test-session"})

        assert isinstance(result, PermissionDecisionApproveForSession)
        assert isinstance(result.approval, PermissionDecisionApproveForSessionApprovalCommands)

    async def test_legacy_dict_permission_handlers_are_supported(self) -> None:
        """The wrapper continues to support handlers typed for the legacy dictionary context."""
        from copilot.generated.rpc import PermissionDecisionApproveOnce
        from copilot.session_events import PermissionRequest

        received_context: dict[str, str] = {}

        def legacy_handler(request: PermissionRequest, context: dict[str, str]) -> Any:
            received_context.update(context)
            return PermissionDecisionApproveOnce()

        from agent_framework_github_copilot._agent import _with_normalized_permission_decisions

        handler = _with_normalized_permission_decisions(legacy_handler)  # type: ignore[arg-type]
        await handler(shell_request(["ls"]), {"session_id": "test-session"})

        assert received_context == {"session_id": "test-session"}

    async def test_handler_exceptions_propagate(self) -> None:
        """Handler failures must keep reaching the SDK, which denies the request."""
        from agent_framework_github_copilot._agent import _with_normalized_permission_decisions

        def failing_handler(_request: Any, _invocation: Any) -> Any:
            raise RuntimeError("handler exploded")

        handler = _with_normalized_permission_decisions(failing_handler)

        with pytest.raises(RuntimeError, match="handler exploded"):
            await handler(shell_request(["ls"]), {"session_id": "test-session"})

    async def test_agent_wires_the_normalizer_into_the_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """End to end: the handler reaching create_session normalizes decisions."""
        from copilot.generated.rpc import (
            PermissionDecisionApproveForSession,
            PermissionDecisionApproveForSessionApprovalCommands,
        )

        def approve_for_session(_request: Any, _invocation: Any) -> Any:
            return PermissionDecisionApproveForSession()

        agent = GitHubCopilotAgent(
            client=mock_client,
            default_options=copilot_options({"on_permission_request": approve_for_session}),
        )
        await agent.start()
        await agent._get_or_create_session(AgentSession())  # type: ignore[reportPrivateUsage]

        handler = mock_client.create_session.call_args.kwargs["on_permission_request"]
        result = await handler(shell_request(["ls"]), {"session_id": "test-session"})

        assert isinstance(result.approval, PermissionDecisionApproveForSessionApprovalCommands)
        assert result.approval.command_identifiers == ["ls"]


class SpyContextProvider(ContextProvider):
    """A context provider that records whether its hooks are called."""

    def __init__(self) -> None:
        super().__init__(source_id="spy-provider")
        self.before_run_called = False
        self.after_run_called = False
        self.before_run_context: Any = None
        self.after_run_context: Any = None

    async def before_run(
        self,
        *,
        agent: Any,
        session: AgentSession,
        context: Any,
        state: dict[str, Any],
    ) -> None:
        self.before_run_called = True
        self.before_run_context = context
        context.instructions.append("Injected by spy provider")

    async def after_run(
        self,
        *,
        agent: Any,
        session: AgentSession,
        context: Any,
        state: dict[str, Any],
    ) -> None:
        self.after_run_called = True
        self.after_run_context = context


class TestGitHubCopilotAgentContextProviders:
    """Test cases for context provider integration."""

    async def test_before_run_called_on_run(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that before_run is called on context providers during run()."""
        mock_session.send_and_wait.return_value = assistant_message_event
        spy = SpyContextProvider()

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[spy])
        session = agent.create_session()
        await agent.run("Hello", session=session)

        assert spy.before_run_called

    async def test_after_run_called_on_run(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that after_run is called on context providers after run()."""
        mock_session.send_and_wait.return_value = assistant_message_event
        spy = SpyContextProvider()

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[spy])
        session = agent.create_session()
        await agent.run("Hello", session=session)

        assert spy.after_run_called

    async def test_provider_instructions_included_in_prompt(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that instructions added by context providers are included in the prompt."""
        mock_session.send_and_wait.return_value = assistant_message_event
        spy = SpyContextProvider()

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[spy])
        session = agent.create_session()
        await agent.run("Hello", session=session)

        sent_prompt = mock_session.send_and_wait.call_args[0][0]
        assert "Injected by spy provider" in sent_prompt

    async def test_after_run_receives_response(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that after_run context contains the agent response."""
        mock_session.send_and_wait.return_value = assistant_message_event
        spy = SpyContextProvider()

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[spy])
        session = agent.create_session()
        await agent.run("Hello", session=session)

        assert spy.after_run_context is not None
        assert spy.after_run_context.response is not None

    async def test_before_run_called_on_streaming(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that before_run is called on context providers during streaming."""
        events = [assistant_delta_event, session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on
        spy = SpyContextProvider()

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[spy])
        session = agent.create_session()
        async for _ in agent.run("Hello", stream=True, session=session):
            pass

        assert spy.before_run_called

    async def test_after_run_called_on_streaming(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that after_run is called on context providers after streaming."""
        events = [assistant_delta_event, session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on
        spy = SpyContextProvider()

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[spy])
        session = agent.create_session()
        async for _ in agent.run("Hello", stream=True, session=session):
            pass

        assert spy.after_run_called

    async def test_provider_instructions_included_in_streaming_prompt(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that instructions from context providers are included in the streaming prompt."""
        events = [assistant_delta_event, session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on
        spy = SpyContextProvider()

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[spy])
        session = agent.create_session()
        async for _ in agent.run("Hello", stream=True, session=session):
            pass

        sent_prompt = mock_session.send.call_args[0][0]
        assert "Injected by spy provider" in sent_prompt

    async def test_context_preserved_across_runs(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that provider state is preserved across multiple runs with the same session."""
        mock_session.send_and_wait.return_value = assistant_message_event
        spy = SpyContextProvider()

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[spy])
        session = agent.create_session()

        await agent.run("Hello", session=session)
        assert spy.before_run_called

        spy.before_run_called = False
        await agent.run("Hello again", session=session)
        assert spy.before_run_called

    async def test_context_messages_included_in_prompt(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that context messages added by providers via extend_messages are included in the prompt."""
        mock_session.send_and_wait.return_value = assistant_message_event

        class MessageInjectingProvider(ContextProvider):
            def __init__(self) -> None:
                super().__init__(source_id="msg-injector")

            async def before_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                context.extend_messages(self, [Message(role="user", contents=[Content.from_text("History message")])])

            async def after_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                pass

        provider = MessageInjectingProvider()
        agent = GitHubCopilotAgent(client=mock_client, context_providers=[provider])
        session = agent.create_session()
        await agent.run("Hello", session=session)

        sent_prompt = mock_session.send_and_wait.call_args[0][0]
        assert "History message" in sent_prompt
        assert "Hello" in sent_prompt

    async def test_context_messages_included_in_streaming_prompt(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that context messages added by providers are included in the streaming prompt."""
        events = [assistant_delta_event, session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

        class MessageInjectingProvider(ContextProvider):
            def __init__(self) -> None:
                super().__init__(source_id="msg-injector")

            async def before_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                context.extend_messages(self, [Message(role="user", contents=[Content.from_text("History message")])])

            async def after_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                pass

        provider = MessageInjectingProvider()
        agent = GitHubCopilotAgent(client=mock_client, context_providers=[provider])
        session = agent.create_session()
        async for _ in agent.run("Hello", stream=True, session=session):
            pass

        sent_prompt = mock_session.send.call_args[0][0]
        assert "History message" in sent_prompt
        assert "Hello" in sent_prompt

    async def test_after_run_not_called_on_error(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
    ) -> None:
        """Test that after_run is NOT called when send_and_wait raises."""
        mock_session.send_and_wait.side_effect = Exception("Request failed")
        spy = SpyContextProvider()

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[spy])
        session = agent.create_session()
        with pytest.raises(AgentException):
            await agent.run("Hello", session=session)

        assert spy.before_run_called
        assert not spy.after_run_called

    async def test_after_run_not_called_on_streaming_error(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_error_event: SessionEvent,
    ) -> None:
        """Test that after_run is NOT called when streaming encounters an error."""
        events = [session_error_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on
        spy = SpyContextProvider()

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[spy])
        session = agent.create_session()
        with pytest.raises(AgentException):
            async for _ in agent.run("Hello", stream=True, session=session):
                pass

        assert spy.before_run_called
        assert not spy.after_run_called

    async def test_multiple_providers_ordering(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that before_run is called in forward order and after_run in reverse order."""
        mock_session.send_and_wait.return_value = assistant_message_event
        call_order: list[str] = []

        class OrderedProvider(ContextProvider):
            def __init__(self, name: str) -> None:
                super().__init__(source_id=name)
                self.name = name

            async def before_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                call_order.append(f"before:{self.name}")

            async def after_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                call_order.append(f"after:{self.name}")

        providers = [OrderedProvider("A"), OrderedProvider("B"), OrderedProvider("C")]
        agent = GitHubCopilotAgent(client=mock_client, context_providers=providers)
        session = agent.create_session()
        await agent.run("Hello", session=session)

        assert call_order == ["before:A", "before:B", "before:C", "after:C", "after:B", "after:A"]

    async def test_history_provider_skip_when_load_messages_false(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that HistoryProvider with load_messages=False is skipped in before_run."""
        mock_session.send_and_wait.return_value = assistant_message_event

        class StubHistoryProvider(HistoryProvider):
            def __init__(self, *, load_messages: bool = True) -> None:
                super().__init__(source_id="stub-history", load_messages=load_messages)
                self.before_run_called = False

            async def before_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                self.before_run_called = True

            async def after_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                self.after_run_called = True

            async def get_messages(
                self, session_id: str | None, *, state: dict[str, Any] | None = None, **kwargs: Any
            ) -> list[Message]:
                return []

            async def save_messages(
                self,
                session_id: str | None,
                messages: Sequence[Message],
                *,
                state: dict[str, Any] | None = None,
                **kwargs: Any,
            ) -> None:
                pass

        skipped_provider = StubHistoryProvider(load_messages=False)
        active_provider = StubHistoryProvider(load_messages=True)
        # Use unique source_ids
        object.__setattr__(skipped_provider, "_source_id", "skipped-history")
        object.__setattr__(active_provider, "_source_id", "active-history")

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[skipped_provider, active_provider])
        session = agent.create_session()
        await agent.run("Hello", session=session)

        assert not skipped_provider.before_run_called
        assert active_provider.before_run_called
        # after_run should still be called even when load_messages=False
        assert skipped_provider.after_run_called
        assert active_provider.after_run_called

    async def test_streaming_after_run_response_has_updates(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that streaming after_run context.response contains the aggregated updates."""
        events = [assistant_delta_event, session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on
        spy = SpyContextProvider()

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[spy])
        session = agent.create_session()
        async for _ in agent.run("Hello", stream=True, session=session):
            pass

        assert spy.after_run_context is not None
        assert spy.after_run_context.response is not None
        assert len(spy.after_run_context.response.messages) > 0
        assert spy.after_run_context.response.messages[0].text == "Hello"

    async def test_streaming_after_run_sets_empty_response_on_no_updates(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that streaming after_run sets an empty response when no updates are yielded."""
        events = [session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on
        spy = SpyContextProvider()

        agent = GitHubCopilotAgent(client=mock_client, context_providers=[spy])
        session = agent.create_session()
        async for _ in agent.run("Hello", stream=True, session=session):
            pass

        assert spy.after_run_called
        assert spy.after_run_context.response is not None
        assert len(spy.after_run_context.response.messages) == 0

    async def test_timeout_preserved_in_session_context_options(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that timeout is preserved in session context options for providers."""
        mock_session.send_and_wait.return_value = assistant_message_event
        observed_options: dict[str, Any] = {}

        class OptionsObserverProvider(ContextProvider):
            def __init__(self) -> None:
                super().__init__(source_id="options-observer")

            async def before_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                observed_options.update(context.options)

            async def after_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                pass

        provider = OptionsObserverProvider()
        agent = GitHubCopilotAgent(client=mock_client, context_providers=[provider])
        session = agent.create_session()
        await agent.run("Hello", session=session, options=cast(Any, {"timeout": 120}))

        assert observed_options.get("timeout") == 120

    async def test_runtime_on_pre_tool_use_forwarded(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Passing on_pre_tool_use at runtime is accepted and forwarded to the session."""
        mock_session.send_and_wait.return_value = assistant_message_event

        def runtime_hook(_input: Any, _context: Any) -> Any:
            return {"permissionDecision": "deny"}

        agent = GitHubCopilotAgent(client=mock_client)
        await agent.run("hello", options=cast(Any, {"on_pre_tool_use": runtime_hook}))

        hooks = mock_client.create_session.call_args.kwargs["hooks"]
        assert hooks == {"on_pre_tool_use": runtime_hook}

    async def test_runtime_on_pre_tool_use_forwarded_streaming(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
    ) -> None:
        """Passing on_pre_tool_use at runtime is accepted on the streaming path too."""
        events = [assistant_delta_event, session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

        def runtime_hook(_input: Any, _context: Any) -> Any:
            return {"permissionDecision": "deny"}

        agent = GitHubCopilotAgent(client=mock_client)
        async for _ in agent.run(
            "hello",
            stream=True,
            options=cast(Any, {"on_pre_tool_use": runtime_hook}),
        ):
            pass

        hooks = mock_client.create_session.call_args.kwargs["hooks"]
        assert hooks == {"on_pre_tool_use": runtime_hook}

    async def test_provider_tools_forwarded_to_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that tools added by context providers are forwarded to session creation."""
        mock_session.send_and_wait.return_value = assistant_message_event

        class ToolInjectingProvider(ContextProvider):
            def __init__(self) -> None:
                super().__init__(source_id="tool-injector")

            async def before_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                from agent_framework._tools import normalize_tools

                def load_skill(skill_name: str) -> str:
                    """Load a skill by name."""
                    return f"Loaded: {skill_name}"

                context.extend_tools(self.source_id, normalize_tools([load_skill]))

        provider = ToolInjectingProvider()
        agent = GitHubCopilotAgent(client=mock_client, context_providers=[provider])
        session = agent.create_session()
        await agent.run("Hello", session=session)

        call_kwargs = mock_client.create_session.call_args.kwargs
        assert call_kwargs.get("tools") is not None
        tool_names = [t.name for t in call_kwargs["tools"]]
        assert "load_skill" in tool_names

    async def test_provider_tools_merged_with_constructor_tools(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that provider tools are merged with constructor tools, not replacing them."""
        mock_session.send_and_wait.return_value = assistant_message_event

        def my_tool(x: str) -> str:
            """A constructor tool."""
            return x

        class ToolInjectingProvider(ContextProvider):
            def __init__(self) -> None:
                super().__init__(source_id="tool-injector")

            async def before_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                from agent_framework._tools import normalize_tools

                def load_skill(skill_name: str) -> str:
                    """Load a skill by name."""
                    return f"Loaded: {skill_name}"

                context.extend_tools(self.source_id, normalize_tools([load_skill]))

        provider = ToolInjectingProvider()
        agent = GitHubCopilotAgent(
            client=mock_client,
            tools=[my_tool],
            context_providers=[provider],
        )
        session = agent.create_session()
        await agent.run("Hello", session=session)

        call_kwargs = mock_client.create_session.call_args.kwargs
        assert call_kwargs.get("tools") is not None
        tool_names = [t.name for t in call_kwargs["tools"]]
        assert "my_tool" in tool_names
        assert "load_skill" in tool_names

    async def test_provider_tools_forwarded_in_streaming(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that provider tools are forwarded in the streaming path."""
        events = [assistant_delta_event, session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

        class ToolInjectingProvider(ContextProvider):
            def __init__(self) -> None:
                super().__init__(source_id="tool-injector")

            async def before_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                from agent_framework._tools import normalize_tools

                def load_skill(skill_name: str) -> str:
                    """Load a skill by name."""
                    return f"Loaded: {skill_name}"

                context.extend_tools(self.source_id, normalize_tools([load_skill]))

        provider = ToolInjectingProvider()
        agent = GitHubCopilotAgent(client=mock_client, context_providers=[provider])
        session = agent.create_session()
        async for _ in agent.run("Hello", stream=True, session=session):
            pass

        call_kwargs = mock_client.create_session.call_args.kwargs
        assert call_kwargs.get("tools") is not None
        tool_names = [t.name for t in call_kwargs["tools"]]
        assert "load_skill" in tool_names

    async def test_provider_tools_forwarded_to_resume_session(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Test that provider tools are forwarded when resuming an existing session."""
        mock_session.send_and_wait.return_value = assistant_message_event

        class ToolInjectingProvider(ContextProvider):
            def __init__(self) -> None:
                super().__init__(source_id="tool-injector")

            async def before_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                from agent_framework._tools import normalize_tools

                def load_skill(skill_name: str) -> str:
                    """Load a skill by name."""
                    return f"Loaded: {skill_name}"

                context.extend_tools(self.source_id, normalize_tools([load_skill]))

        provider = ToolInjectingProvider()
        agent = GitHubCopilotAgent(client=mock_client, context_providers=[provider])
        session = agent.create_session()
        session.service_session_id = "existing-id"
        await agent.run("Hello", session=session)

        mock_client.create_session.assert_not_called()
        mock_client.resume_session.assert_called_once()
        call_kwargs = mock_client.resume_session.call_args.kwargs
        assert call_kwargs.get("tools") is not None
        tool_names = [t.name for t in call_kwargs["tools"]]
        assert "load_skill" in tool_names

    async def test_provider_tools_forwarded_to_resume_session_streaming(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_delta_event: SessionEvent,
        session_idle_event: SessionEvent,
    ) -> None:
        """Test that provider tools are forwarded when resuming an existing session in streaming mode."""
        events = [assistant_delta_event, session_idle_event]

        def mock_on(handler: Any) -> Any:
            for event in events:
                handler(event)
            return lambda: None

        mock_session.on = mock_on

        class ToolInjectingProvider(ContextProvider):
            def __init__(self) -> None:
                super().__init__(source_id="tool-injector")

            async def before_run(
                self,
                *,
                agent: Any,
                session: AgentSession,
                context: Any,
                state: dict[str, Any],
            ) -> None:
                from agent_framework._tools import normalize_tools

                def load_skill(skill_name: str) -> str:
                    """Load a skill by name."""
                    return f"Loaded: {skill_name}"

                context.extend_tools(self.source_id, normalize_tools([load_skill]))

        provider = ToolInjectingProvider()
        agent = GitHubCopilotAgent(client=mock_client, context_providers=[provider])
        session = agent.create_session()
        session.service_session_id = "existing-id"
        async for _ in agent.run("Hello", stream=True, session=session):
            pass

        mock_client.create_session.assert_not_called()
        mock_client.resume_session.assert_called_once()
        call_kwargs = mock_client.resume_session.call_args.kwargs
        assert call_kwargs.get("tools") is not None
        tool_names = [t.name for t in call_kwargs["tools"]]
        assert "load_skill" in tool_names

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("resume", [False, True])
    @pytest.mark.parametrize("agent_type", [GitHubCopilotAgent, RawGitHubCopilotAgent])
    async def test_provider_function_middleware_rejected_before_sdk_session(
        self,
        mock_client: MagicMock,
        completed_copilot_session: MagicMock,
        provider_function_middleware: tuple[ContextProvider, FunctionTool, AsyncMock, AsyncMock],
        stream: bool,
        resume: bool,
        agent_type: type[RawGitHubCopilotAgent[GitHubCopilotOptions]],
    ) -> None:
        provider, _, tool_body, policy = provider_function_middleware
        agent = agent_type(client=mock_client, context_providers=[provider])
        session = agent.create_session()
        if resume:
            session.service_session_id = "existing-id"

        with pytest.raises(MiddlewareException, match="does not support function middleware.*context providers"):
            if stream:
                await agent.run("Hello", stream=True, session=session).get_final_response()
            else:
                await agent.run("Hello", session=session)

        mock_client.create_session.assert_not_called()
        mock_client.resume_session.assert_not_called()
        completed_copilot_session.send.assert_not_called()
        completed_copilot_session.send_and_wait.assert_not_called()
        tool_body.assert_not_called()
        policy.assert_not_called()

    @pytest.mark.parametrize("stream", [False, True])
    async def test_provider_function_middleware_checked_on_each_run(
        self,
        mock_client: MagicMock,
        completed_copilot_session: MagicMock,
        provider_function_middleware: tuple[ContextProvider, FunctionTool, AsyncMock, AsyncMock],
        stream: bool,
    ) -> None:
        provider, provider_tool, tool_body, policy = provider_function_middleware
        agent = GitHubCopilotAgent(client=mock_client, context_providers=[provider])
        session = agent.create_session()
        session.state[provider.source_id] = {"include_middleware": False}

        await agent.run("Hello", session=session)
        sdk_tool = mock_client.create_session.call_args.kwargs["tools"][0]
        assert sdk_tool.name == provider_tool.name
        result = await sdk_tool.handler(ToolInvocation(arguments={"value": "test"}))
        assert result.result_type == "success"
        tool_body.assert_awaited_once_with("test")

        session.state[provider.source_id]["include_middleware"] = True
        with pytest.raises(MiddlewareException, match="does not support function middleware.*context providers"):
            if stream:
                await agent.run("Hello again", stream=True, session=session).get_final_response()
            else:
                await agent.run("Hello again", session=session)

        mock_client.create_session.assert_awaited_once()
        mock_client.resume_session.assert_not_called()
        completed_copilot_session.send_and_wait.assert_awaited_once()
        completed_copilot_session.send.assert_not_called()
        tool_body.assert_awaited_once_with("test")
        policy.assert_not_called()

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("resume", [False, True])
    async def test_provider_function_middleware_blocks_tool_with_agent(
        self,
        provider_function_middleware: tuple[ContextProvider, FunctionTool, AsyncMock, AsyncMock],
        tool_calling_chat_client: BaseChatClient[ChatOptions[Any]],
        stream: bool,
        resume: bool,
    ) -> None:
        provider, _, tool_body, policy = provider_function_middleware
        agent = Agent(client=tool_calling_chat_client, context_providers=[provider])
        session = agent.create_session()
        if resume:
            session.service_session_id = "existing-id"

        if stream:
            response = await agent.run("Hello", stream=True, session=session).get_final_response()
        else:
            response = await agent.run("Hello", session=session)

        results = [
            content
            for message in response.messages
            for content in message.contents
            if content.type == "function_result"
        ]
        assert len(results) == 1
        assert "Function policy denied the call" in str(results[0].exception)
        policy.assert_awaited_once()
        tool_body.assert_not_called()


class TestGitHubCopilotAttachments:
    """Tests for forwarding inline binary message content as Copilot attachments."""

    async def test_data_content_forwarded_as_blob_attachment(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """Non-streaming: DataContent is sent to the SDK as an inline blob attachment."""
        mock_session.send_and_wait.return_value = assistant_message_event
        image_bytes = b"\x89PNG\r\n\x1a\n-fake-image"
        message = Message(
            role="user",
            contents=[
                Content.from_text("Describe this image"),
                Content.from_data(data=image_bytes, media_type="image/png"),
            ],
        )

        agent = GitHubCopilotAgent(client=mock_client)
        await agent.run(message)

        attachments = mock_session.send_and_wait.call_args.kwargs["attachments"]
        assert attachments is not None
        assert len(attachments) == 1
        assert attachments[0]["type"] == "blob"
        assert attachments[0]["mimeType"] == "image/png"
        assert base64.b64decode(attachments[0]["data"]) == image_bytes

    async def test_data_content_forwarded_as_blob_attachment_streaming(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        session_idle_event: SessionEvent,
    ) -> None:
        """Streaming: DataContent is sent to the SDK as an inline blob attachment."""

        def mock_on(handler: Any) -> Any:
            handler(session_idle_event)
            return lambda: None

        mock_session.on = mock_on
        image_bytes = b"\x89PNG\r\n\x1a\n-fake-image"
        message = Message(
            role="user",
            contents=[
                Content.from_text("Describe this image"),
                Content.from_data(data=image_bytes, media_type="image/png"),
            ],
        )

        agent = GitHubCopilotAgent(client=mock_client)
        async for _ in agent.run(message, stream=True):
            pass

        attachments = mock_session.send.call_args.kwargs["attachments"]
        assert attachments is not None
        assert len(attachments) == 1
        assert attachments[0]["type"] == "blob"
        assert attachments[0]["mimeType"] == "image/png"
        assert base64.b64decode(attachments[0]["data"]) == image_bytes

    async def test_text_only_message_sends_no_attachments(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """A text-only message results in no attachments being forwarded."""
        mock_session.send_and_wait.return_value = assistant_message_event

        agent = GitHubCopilotAgent(client=mock_client)
        await agent.run("Just text, no attachments")

        assert mock_session.send_and_wait.call_args.kwargs["attachments"] is None

    def test_prepare_attachments_skips_data_without_media_type(self) -> None:
        """Data content lacking a media type is dropped rather than sent without a MIME type."""
        content = Content.from_data(data=b"payload", media_type="application/octet-stream")
        content.media_type = None
        message = Message(role="user", contents=[content])

        attachments = GitHubCopilotAgent._prepare_attachments_for_copilot([message])

        assert attachments is None

    async def test_non_base64_data_uri_is_skipped_not_raised(
        self,
        mock_client: MagicMock,
        mock_session: MagicMock,
        assistant_message_event: SessionEvent,
    ) -> None:
        """A non-base64 ``data:`` URI is skipped by the send path instead of failing the request.

        Uses ``RawGitHubCopilotAgent`` (no telemetry layer) to isolate the provider's own
        attachment handling. The telemetry layer in ``GitHubCopilotAgent`` independently
        serializes message content and would trip a separate core limitation on this
        contrived input, which is unrelated to attachment forwarding.
        """
        mock_session.send_and_wait.return_value = assistant_message_event
        # ``Content.from_uri`` classifies this as type="data" but it is not base64-encoded,
        # so extracting its bytes raises ContentError internally.
        non_base64 = Content.from_uri("data:text/plain,hello")
        assert non_base64.type == "data"
        message = Message(role="user", contents=[Content.from_text("hi"), non_base64])

        agent = RawGitHubCopilotAgent(client=mock_client)
        # Should complete without raising.
        await agent.run(message)

        assert mock_session.send_and_wait.call_args.kwargs["attachments"] is None

    def test_prepare_attachments_skips_non_base64_data_uri(self) -> None:
        """The helper drops a non-base64 ``data:`` URI rather than raising ContentError."""
        message = Message(role="user", contents=[Content.from_uri("data:text/plain,hello")])

        attachments = GitHubCopilotAgent._prepare_attachments_for_copilot([message])

        assert attachments is None


# ---------------------------------------------------------------------------
# Integration tests — require GitHub Actions auth or explicit local opt-in
# ---------------------------------------------------------------------------
def _copilot_integration_configured() -> bool:
    actions_auth = os.getenv("GITHUB_ACTIONS", "").lower() == "true" and bool(os.getenv("GITHUB_TOKEN", "").strip())
    local_opt_in = os.getenv("RUN_COPILOT_INTEGRATION_TESTS", "").lower() == "true"
    return actions_auth or local_opt_in


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ({}, False),
        ({"GITHUB_TOKEN": "unrelated-token"}, False),
        ({"GITHUB_ACTIONS": "true"}, False),
        ({"GITHUB_ACTIONS": "true", "GITHUB_TOKEN": "actions-token"}, True),
        ({"RUN_COPILOT_INTEGRATION_TESTS": "true"}, True),
    ],
)
def test_copilot_integration_configured(
    monkeypatch: pytest.MonkeyPatch,
    environment: dict[str, str],
    expected: bool,
) -> None:
    """Integration tests require Actions auth or an explicit local opt-in."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("RUN_COPILOT_INTEGRATION_TESTS", raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    assert _copilot_integration_configured() is expected


skip_if_copilot_integration_tests_disabled = pytest.mark.skipif(
    not _copilot_integration_configured(),
    reason=(
        "GitHub Actions auth is unavailable and RUN_COPILOT_INTEGRATION_TESTS is not true; skipping integration tests."
    ),
)


@tool(approval_mode="never_require")
def get_weather(location: str) -> str:
    """Get the weather for a given location."""
    return f"The weather in {location} is sunny with a high of 25C."


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_copilot_integration_tests_disabled
async def test_integration_run_with_simple_prompt_returns_response() -> None:
    """Integration test: basic non-streaming response."""
    agent = GitHubCopilotAgent(
        instructions="You are a helpful assistant. Keep your answers short.",
        default_options=copilot_options({"on_permission_request": PermissionHandler.approve_all}),
    )

    async with agent:
        session = agent.create_session()
        response = await agent.run("What is 2 + 2? Answer with just the number.", session=session)

        assert response is not None
        assert len(response.messages) > 0
        assert "4" in response.text

        if isinstance(session.service_session_id, str) and agent._client:
            await agent._client.delete_session(session.service_session_id)


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_copilot_integration_tests_disabled
async def test_integration_run_streaming_returns_updates() -> None:
    """Integration test: streaming response yields updates."""
    agent = GitHubCopilotAgent(
        instructions="You are a helpful assistant. Keep your answers short.",
        default_options=copilot_options({"on_permission_request": PermissionHandler.approve_all}),
    )

    async with agent:
        session = agent.create_session()
        updates = []
        async for chunk in agent.run("Count from 1 to 5.", stream=True, session=session):
            updates.append(chunk)

        assert len(updates) > 0
        full_text = "".join(u.text for u in updates if u.text)
        assert len(full_text) > 0

        if isinstance(session.service_session_id, str) and agent._client:
            await agent._client.delete_session(session.service_session_id)


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_copilot_integration_tests_disabled
async def test_integration_run_with_function_tool_invokes_tool() -> None:
    """Integration test: function tool is invoked by the agent."""
    agent = GitHubCopilotAgent(
        instructions="You are a helpful weather agent. Use the get_weather tool to answer weather questions.",
        tools=[get_weather],
        default_options=copilot_options({"on_permission_request": PermissionHandler.approve_all}),
    )

    async with agent:
        session = agent.create_session()
        response = await agent.run("What's the weather like in Seattle?", session=session)

        assert response is not None
        assert len(response.messages) > 0
        assert any(word in response.text.lower() for word in ["sunny", "25", "weather", "seattle"])

        if isinstance(session.service_session_id, str) and agent._client:
            await agent._client.delete_session(session.service_session_id)


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_copilot_integration_tests_disabled
async def test_integration_run_with_session_maintains_context() -> None:
    """Integration test: session maintains conversation context across turns."""
    agent = GitHubCopilotAgent(
        instructions="You are a helpful assistant. Keep your answers short.",
        default_options=copilot_options({"on_permission_request": PermissionHandler.approve_all}),
    )

    async with agent:
        session = agent.create_session()

        response1 = await agent.run("My name is Alice.", session=session)
        assert response1 is not None

        response2 = await agent.run("What is my name?", session=session)

        assert response2 is not None
        assert "alice" in response2.text.lower()

        if isinstance(session.service_session_id, str) and agent._client:
            await agent._client.delete_session(session.service_session_id)


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_copilot_integration_tests_disabled
async def test_integration_run_with_session_resume_continues_conversation() -> None:
    """Integration test: session can be resumed by ID."""
    agent = GitHubCopilotAgent(
        instructions="You are a helpful assistant. Keep your answers short.",
        default_options=copilot_options({"on_permission_request": PermissionHandler.approve_all}),
    )

    async with agent:
        session1 = agent.create_session()
        await agent.run("Remember this number: 42.", session=session1)

        session_id = session1.service_session_id
        assert isinstance(session_id, str)

        session2 = AgentSession()
        session2.service_session_id = session_id

        response = await agent.run("What number did I ask you to remember?", session=session2)

        assert response is not None
        assert "42" in response.text

        if agent._client:
            await agent._client.delete_session(session_id)


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_copilot_integration_tests_disabled
async def test_integration_run_with_shell_permissions_executes_command() -> None:
    """Integration test: shell commands can be executed with permission handler."""
    agent = GitHubCopilotAgent(
        instructions="You are a helpful assistant that can execute shell commands.",
        default_options=copilot_options({"on_permission_request": PermissionHandler.approve_all}),
    )

    async with agent:
        session = agent.create_session()
        response = await agent.run("Run a shell command to print 'hello world'", session=session)

        assert response is not None
        assert "hello" in response.text.lower()

        if isinstance(session.service_session_id, str) and agent._client:
            await agent._client.delete_session(session.service_session_id)
