# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import re
import sys
import warnings
import weakref
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    Awaitable,
    Callable,
    Collection,
    Mapping,
    MutableMapping,
    Sequence,
)
from pathlib import Path
from typing import Any, ClassVar, Generic, Literal, Self, TypedDict, cast, overload

from agent_framework import (
    AgentMiddlewareLayer,
    AgentMiddlewareTypes,
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    BaseAgent,
    Content,
    ContextProvider,
    ContextProvidersMixin,
    FunctionInvocationContext,
    HistoryProvider,
    Message,
    MiddlewareTypes,
    ResponseStream,
    SessionContext,
    UsageDetails,
    add_usage_details,
    normalize_messages,
)
from agent_framework._agents import _tool_approval_source_ids  # pyright: ignore[reportPrivateUsage]
from agent_framework._mcp import MCPTool
from agent_framework._middleware import categorize_middleware
from agent_framework._settings import load_settings
from agent_framework._telemetry import mark_feature_used
from agent_framework._tools import (
    _PARENT_SERVICE_SESSION_STATE_KEYS_CONTEXT_KEY,  # pyright: ignore[reportPrivateUsage]
    _PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY,  # pyright: ignore[reportPrivateUsage]
    FunctionTool,
    ToolTypes,
)
from agent_framework._types import (
    AgentRunInputs,
    _get_data_bytes_as_str,  # pyright: ignore[reportPrivateUsage]
    normalize_tools,
)
from agent_framework.exceptions import AgentException, ContentError, MiddlewareException
from agent_framework.observability import AgentTelemetryLayer
from pydantic import BaseModel

from ._feature_usage import FeatureIndex

if sys.version_info >= (3, 13):
    from typing import TypeVar  # pragma: no cover
else:
    from typing_extensions import TypeVar  # pragma: no cover

try:
    from copilot import (
        CopilotClient,
        CopilotSession,
        RuntimeConnection,
        TelemetryConfig,
    )
    from copilot.generated.rpc import (
        PermissionDecisionApproveForSession,
        PermissionDecisionApproveForSessionApproval,
        PermissionDecisionApproveForSessionApprovalCommands,
        PermissionDecisionApproveForSessionApprovalCustomTool,
        PermissionDecisionApproveForSessionApprovalExtensionManagement,
        PermissionDecisionApproveForSessionApprovalExtensionPermissionAccess,
        PermissionDecisionApproveForSessionApprovalMCP,
        PermissionDecisionApproveForSessionApprovalMemory,
        PermissionDecisionApproveForSessionApprovalRead,
        PermissionDecisionApproveForSessionApprovalWrite,
        PermissionDecisionApproveOnce,
        PermissionDecisionUserNotAvailable,
    )
    from copilot.session import (
        Attachment,
        BlobAttachment,
        MCPServerConfig,
        PermissionInvocation,
        PermissionRequestResult,
        PreToolUseHandler,
        PreToolUseHookOutput,
        ProviderConfig,
        SessionHooks,
        SystemMessageConfig,
    )
    from copilot.session_events import (
        AssistantUsageData,
        PermissionRequest,
        PermissionRequestCustomTool,
        PermissionRequestExtensionManagement,
        PermissionRequestExtensionPermissionAccess,
        PermissionRequestMcp,
        PermissionRequestMemory,
        PermissionRequestRead,
        PermissionRequestShell,
        PermissionRequestUrl,
        PermissionRequestWrite,
        SessionEvent,
        SessionEventType,
    )
    from copilot.tools import Tool as CopilotTool
    from copilot.tools import ToolInvocation, ToolResult
except ImportError as _copilot_import_error:
    raise ImportError(
        "GitHubCopilotAgent requires the 'github-copilot-sdk' package, which is only available on Python 3.11+. "
        "Please use Python 3.11 or later."
    ) from _copilot_import_error

DEFAULT_TIMEOUT_SECONDS: float = 60.0
"""Default timeout in seconds for Copilot requests."""

_PermissionHandlerContext = Any
"""Compatibility context accepted by permission handlers across SDK versions."""

PermissionHandlerType = Callable[
    [PermissionRequest, _PermissionHandlerContext],
    "PermissionRequestResult | Awaitable[PermissionRequestResult]",
]
"""Type for permission request handlers. Supports both sync and async callbacks."""

AsyncPermissionHandlerType = Callable[
    [PermissionRequest, _PermissionHandlerContext], "Awaitable[PermissionRequestResult]"
]
"""Type for permission request handlers that are always asynchronous."""

_SdkAsyncPermissionHandlerType = Callable[
    [PermissionRequest, PermissionInvocation], "Awaitable[PermissionRequestResult]"
]


FunctionApprovalCallback = Callable[[Content], "bool | Awaitable[bool]"]
"""Deprecated approval callback for ``FunctionTool`` instances declared with
``approval_mode="always_require"``.

.. deprecated::
    Use the SDK ``on_pre_tool_use`` hook together with ``on_permission_request``
    instead. The default ``on_pre_tool_use`` hook returns ``"ask"`` for
    ``always_require`` tools and routes the decision to ``on_permission_request``.

The callback receives a ``FunctionCallContent`` describing the pending call
(``name``, ``arguments``, and a synthetic ``call_id``) and must return ``True``
to allow execution or ``False`` to deny it. Both synchronous and ``await``-able
return values are supported.
"""


async def _resolve_function_approval(
    callback: FunctionApprovalCallback | None,
    func_tool: FunctionTool,
    arguments: Mapping[str, Any] | None,
) -> bool:
    """Run the deprecated agent-level approval callback for a pending tool call.

    Returns ``True`` only when ``callback`` is configured and explicitly returns
    a truthy value. A missing callback or any callback failure is treated as a
    denial so the secure-by-default policy holds even if the user code raises.
    """
    if callback is None:
        return False
    request = Content.from_function_call(
        call_id=f"af-copilot-approval::{func_tool.name}",
        name=func_tool.name,
        arguments=None if arguments is None else dict(arguments),
    )
    try:
        outcome = callback(request)
        if inspect.isawaitable(outcome):
            outcome = await outcome
    except Exception:
        logger.exception(
            "on_function_approval callback raised for tool '%s'; denying execution.",
            func_tool.name,
        )
        return False
    return bool(outcome)


logger = logging.getLogger("agent_framework.github_copilot")

# Minimum supported Copilot CLI runtime version.
_MIN_COPILOT_CLI_VERSION = (1, 0, 85)
_VERSION_PREFIX = re.compile(r"^\s*v?(\d+)\.(\d+)\.(\d+)")


def _parse_cli_version(version: object) -> tuple[int, int, int] | None:
    """Parse the leading ``major.minor.patch`` of a CLI version, ignoring any suffix."""
    if not isinstance(version, str):
        return None
    match = _VERSION_PREFIX.match(version)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


async def _ensure_supported_cli_version(client: CopilotClient) -> None:
    """Raise ``AgentException`` unless the connected Copilot CLI meets the minimum version."""
    minimum = ".".join(str(part) for part in _MIN_COPILOT_CLI_VERSION)
    try:
        version: object = (await client.get_status()).version
    except Exception as ex:
        raise AgentException(
            f"GitHub Copilot CLI version {minimum} or higher is required, but the version could not be determined."
        ) from ex
    parsed = _parse_cli_version(version)
    if parsed is None or parsed < _MIN_COPILOT_CLI_VERSION:
        raise AgentException(
            f"GitHub Copilot CLI version {minimum} or higher is required, but version '{version}' was detected."
        )


def _to_response_schema(response_format: Any) -> Any:
    """Return a value the Copilot SDK can JSON-serialize as ``response_schema``.

    Pydantic model classes are passed through unchanged. Any other mapping (for example a
    ``MappingProxyType`` or ``UserDict``) is converted, recursively, to plain ``dict``/``list`` objects.
    """
    if response_format is None or isinstance(response_format, type):
        return response_format

    def _plain(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {key: _plain(item) for key, item in cast(Mapping[Any, Any], value).items()}
        if isinstance(value, (list, tuple)):
            return [_plain(item) for item in cast(Sequence[Any], value)]
        return value

    return _plain(response_format)


def _provider_service_session_state_keys(agent: object, client: object | None) -> frozenset[str]:
    """Return provider-owned session-state keys declared by the Copilot agent or client."""
    keys: set[str] = set()
    for owner in (agent, client):
        declared = getattr(owner, "service_session_state_keys", ())
        if isinstance(declared, (list, tuple, set, frozenset)):
            keys.update(key for key in cast(Collection[Any], declared) if isinstance(key, str))
    return frozenset(keys)


# One lock per (CopilotClient, service session ID), shared across agents that share a client.
# Entries disappear once no run holds or awaits the lock.
_SESSION_RUN_LOCKS: weakref.WeakValueDictionary[tuple[int, str], asyncio.Lock] = weakref.WeakValueDictionary()

_MCP_TOOL_MESSAGE = (
    "MCP server '{name}' cannot be passed to GitHubCopilotAgent as a tool: the Copilot SDK "
    "connects to MCP servers itself, so a framework-managed MCPTool would keep none of its "
    "framework behavior. Configure the server natively instead, for example "
    "default_options={{'mcp_servers': {{'{name}': {{'type': 'stdio', 'command': 'python', "
    "'args': ['server.py'], 'tools': ['*']}}}}}}, or use an Agent with a chat client, where the "
    "framework owns the connection."
)


def _reject_mcp_tools(tools: Sequence[Any]) -> None:
    """Refuse MCP servers handed in as tools, from whichever option carried them."""
    for tool in tools:
        if isinstance(tool, MCPTool):
            raise TypeError(_MCP_TOOL_MESSAGE.format(name=tool.name))


def _deny_all_permissions(
    _request: PermissionRequest,
    _invocation: _PermissionHandlerContext,
) -> PermissionRequestResult:
    """Default permission handler that denies all requests."""
    return PermissionDecisionUserNotAvailable()


def _derive_session_approval(request: PermissionRequest) -> PermissionDecisionApproveForSessionApproval | None:
    """Build the session-scoped approval implied by ``request``.

    ``PermissionDecisionApproveForSession.approval`` describes *what* is being approved for
    the remainder of the session. Its shape is dictated by the prompt that triggered it, so
    it can be reconstructed from the request itself.

    Args:
        request: The permission request the decision is responding to.

    Returns:
        The approval covering ``request``, or ``None`` for request kinds that have no
        session-scoped approval representation (such as ``hook`` prompts).
    """
    if isinstance(request, PermissionRequestShell):
        return PermissionDecisionApproveForSessionApprovalCommands(
            command_identifiers=[command.identifier for command in request.commands]
        )
    if isinstance(request, PermissionRequestRead):
        return PermissionDecisionApproveForSessionApprovalRead()
    if isinstance(request, PermissionRequestWrite):
        return PermissionDecisionApproveForSessionApprovalWrite()
    if isinstance(request, PermissionRequestMcp):
        return PermissionDecisionApproveForSessionApprovalMCP(
            server_name=request.server_name, tool_name=request.tool_name
        )
    if isinstance(request, PermissionRequestCustomTool):
        return PermissionDecisionApproveForSessionApprovalCustomTool(tool_name=request.tool_name)
    if isinstance(request, PermissionRequestMemory):
        return PermissionDecisionApproveForSessionApprovalMemory()
    if isinstance(request, PermissionRequestExtensionManagement):
        return PermissionDecisionApproveForSessionApprovalExtensionManagement(operation=request.operation)
    if isinstance(request, PermissionRequestExtensionPermissionAccess):
        return PermissionDecisionApproveForSessionApprovalExtensionPermissionAccess(
            extension_name=request.extension_name
        )
    return None


def _normalize_permission_decision(
    decision: PermissionRequestResult,
    request: PermissionRequest,
) -> PermissionRequestResult:
    """Fill in the missing scope of an under-specified ``approve-for-session`` decision.

    ``PermissionDecisionApproveForSession`` carries an optional ``approval`` (tool prompts)
    and an optional ``domain`` (URL prompts), so ``PermissionDecisionApproveForSession()``
    is constructible with neither. That serializes to ``{"kind": "approve-for-session"}``,
    which the Copilot CLI cannot interpret -- it crashes with ``Cannot read properties of
    undefined (reading 'commandIdentifiers')``, taking the whole run down with it. This
    reconstructs structured tool scopes from ``request`` and narrows to a single request
    when an exact session scope cannot be safely inferred.

    The decision is only ever narrowed, never widened: URL prompts, prompts that do not
    offer session-scoped approval, and request kinds with no session approval representation
    are downgraded to a single-use approval.

    Args:
        decision: The decision returned by the caller's permission handler.
        request: The permission request the decision is responding to.

    Returns:
        ``decision`` unchanged unless it is an ``approve-for-session`` decision missing both
        ``approval`` and ``domain``, in which case an equivalent fully-scoped decision (or a
        narrower single-use approval) is returned. The input is never mutated.
    """
    if not isinstance(decision, PermissionDecisionApproveForSession):
        return decision
    if decision.approval is not None or decision.domain is not None:
        return decision

    try:
        if isinstance(request, PermissionRequestUrl):
            logger.warning(
                "Permission handler returned an unscoped 'approve-for-session' decision for a URL prompt, "
                "but Agent Framework cannot safely derive the Copilot CLI's exact URL permission scope. "
                "Approving this request only. Return "
                "PermissionDecisionApproveForSession(domain=...) to approve a domain for the session.",
            )
            return PermissionDecisionApproveOnce()

        # Only shell and write prompts advertise this; other kinds always allow session approval.
        if not getattr(request, "can_offer_session_approval", True):
            logger.warning(
                "Permission handler returned an 'approve-for-session' decision for a '%s' prompt that does not "
                "offer session-scoped approval. Approving this request only.",
                request.kind,
            )
            return PermissionDecisionApproveOnce()

        approval = _derive_session_approval(request)
    except Exception:
        logger.exception(
            "Failed to derive the session approval for a '%s' permission prompt. Approving this request only.",
            getattr(request, "kind", "unknown"),
        )
        return PermissionDecisionApproveOnce()

    if approval is None:
        logger.warning(
            "Permission handler returned an unscoped 'approve-for-session' decision for a '%s' prompt, which has "
            "no session-scoped approval. Approving this request only.",
            request.kind,
        )
        return PermissionDecisionApproveOnce()
    return PermissionDecisionApproveForSession(approval=approval)


def _with_normalized_permission_decisions(handler: PermissionHandlerType) -> _SdkAsyncPermissionHandlerType:
    """Wrap a permission handler so its decisions are normalized before reaching the SDK.

    Exceptions raised by ``handler`` deliberately propagate: the SDK already catches them
    and denies the request, and preserving that keeps the secure-by-default behavior.

    Args:
        handler: The caller-supplied permission handler. May be sync or async.

    Returns:
        An async handler delegating to ``handler`` and normalizing its result.
    """

    async def normalized_handler(
        request: PermissionRequest, invocation: PermissionInvocation
    ) -> PermissionRequestResult:
        result = handler(request, cast(PermissionInvocation, dict(invocation)))
        if inspect.isawaitable(result):
            result = await result
        return _normalize_permission_decision(result, request)

    return normalized_handler


def _parse_telemetry_config(raw: str) -> TelemetryConfig | None:
    # GITHUB_COPILOT_TELEMETRY and matching .env values are read as plain strings while the
    # Copilot SDK expects a mapping, so parse here before the value reaches CopilotClient.
    # Malformed values are logged and ignored so a bad telemetry setting cannot prevent the
    # agent from starting.
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning(
            "Ignoring malformed GITHUB_COPILOT_TELEMETRY value; expected a JSON object with TelemetryConfig keys."
        )
        return None
    if not isinstance(parsed, dict):
        logger.warning(
            "Ignoring invalid GITHUB_COPILOT_TELEMETRY value; expected a JSON object with TelemetryConfig keys."
        )
        return None
    return cast(TelemetryConfig, parsed)


def _client_working_directory(client: CopilotClient | None) -> str | None:
    """Best-effort read of the working directory an injected client configured.

    A client created with ``CopilotClient(working_directory=...)`` spawns the CLI process
    in that directory, so the CLI resolves ``.github/hooks/`` relative to it rather than to
    this process. The SDK keeps the value on a private options object, so this is read
    defensively: if the attribute ever moves, hook detection falls back to the process
    working directory instead of failing.
    """
    options = getattr(client, "_options", None)
    working_directory = getattr(options, "working_directory", None)
    return working_directory if isinstance(working_directory, str) else None


def _resolve_effective_working_directory(session_working_directory: str | None, client: CopilotClient | None) -> Path:
    """Resolve the directory the CLI will treat as the workspace, mirroring the SDK.

    The SDK resolves in this order: the session's ``working_directory`` when supplied,
    otherwise the CLI process's own directory, which is the injected client's configured
    ``working_directory`` when it set one and this process's directory otherwise.
    """
    if session_working_directory:
        return Path(session_working_directory)
    client_working_directory = _client_working_directory(client)
    if client_working_directory:
        return Path(client_working_directory)
    return Path.cwd()


def _has_file_hooks(working_directory: Path) -> bool:
    """Return whether ``.github/hooks/`` holds hook definitions the CLI would otherwise load."""
    try:
        return any((working_directory / ".github" / "hooks").iterdir())
    except OSError:
        # Missing directory, unreadable path, or a file where the directory would be:
        # there is nothing the caller needs to know about.
        return False


class GitHubCopilotSettings(TypedDict, total=False):
    """GitHub Copilot model settings.

    Settings are resolved in this order: explicit keyword arguments, values from an
    explicitly provided .env file, then environment variables with the prefix
    'GITHUB_COPILOT_'.

    Keys:
        cli_path: Path to the Copilot CLI executable.
            Can be set via environment variable GITHUB_COPILOT_CLI_PATH.
        model: Model to use (e.g., "gpt-5", "claude-sonnet-4").
            Can be set via environment variable GITHUB_COPILOT_MODEL.
        timeout: Request timeout in seconds.
            Can be set via environment variable GITHUB_COPILOT_TIMEOUT.
        log_level: CLI log level.
            Can be set via environment variable GITHUB_COPILOT_LOG_LEVEL.
        base_directory: Directory where the CLI stores session state, configuration,
            and other persistent data. Can be set via environment variable
            GITHUB_COPILOT_BASE_DIRECTORY. Defaults to ~/.copilot when not set.
            Only applicable when the SDK spawns the CLI process (ignored when
            connecting to an external server via a pre-configured client).
        telemetry: OpenTelemetry configuration for the Copilot CLI process. This is
            passed to the SDK client when it is created by the agent. Values coming
            from GITHUB_COPILOT_TELEMETRY or a .env file arrive as a JSON string and
            are parsed into a mapping before they reach the SDK.
    """

    cli_path: str | None
    model: str | None
    timeout: float | None
    log_level: str | None
    base_directory: str | None
    telemetry: dict[str, Any] | str | None


class GitHubCopilotOptions(TypedDict, total=False):
    """GitHub Copilot-specific options.

    The keys below have first-class typing and inline documentation because they are
    the commonly used options. They are **not** an exhaustive list: any other
    parameter accepted by the Copilot SDK's ``create_session`` (for example
    ``reasoning_effort``, ``context_tier``, ``enable_citations``, ``available_tools``,
    ``memory``, ...) may also be supplied and is forwarded verbatim to the SDK. An
    unrecognized parameter name surfaces as a ``TypeError`` from the SDK, so typos are
    caught rather than silently ignored.
    """

    system_message: SystemMessageConfig
    """System message configuration for the session. Use mode 'append' to add to the default
    system prompt, or 'replace' to completely override it."""

    cli_path: str
    """Path to the Copilot CLI executable. Defaults to GITHUB_COPILOT_CLI_PATH environment variable
    or 'copilot' in PATH."""

    model: str
    """Model to use (e.g., "gpt-5", "claude-sonnet-4"). Defaults to GITHUB_COPILOT_MODEL environment variable."""

    timeout: float
    """Request timeout in seconds. Defaults to GITHUB_COPILOT_TIMEOUT environment variable or 60 seconds."""

    log_level: str
    """CLI log level. Defaults to GITHUB_COPILOT_LOG_LEVEL environment variable."""

    on_permission_request: PermissionHandlerType
    """Permission request handler.
    Called when Copilot requests permission to perform an action (shell, read, write, etc.).
    Takes a PermissionRequest and context dict, returns PermissionRequestResult.
    If not provided, all permission requests will be denied by default.
    """

    mcp_servers: dict[str, MCPServerConfig]
    """MCP (Model Context Protocol) server configurations.
    A dictionary mapping server names to their configurations.
    Supports both local (stdio) and remote (HTTP/SSE) servers.
    """

    provider: ProviderConfig
    """Custom API provider configuration for BYOK (Bring Your Own Key) scenarios.
    Allows routing requests through your own OpenAI, Azure, or Anthropic endpoint
    instead of the default GitHub Copilot backend.
    """

    instruction_directories: list[str]
    """Additional directories to search for custom instruction files.
    Lets applications point the CLI at project-specific or team-shared instruction
    files beyond the default locations.
    """

    skill_directories: list[str]
    """Directories containing SKILL.md files to load into the Copilot CLI session.
    These are loaded natively by the Copilot CLI process, letting applications point
    the CLI at project-specific or team-shared skills beyond the default locations.
    """

    disabled_skills: list[str]
    """Names of skills to disable for the session.
    Lets applications opt out of specific skills that would otherwise be discovered
    from ``skill_directories`` or the default locations.
    """

    base_directory: str
    """Directory where the CLI stores session state, configuration, and other persistent data."""

    enable_file_hooks: bool
    """Whether the CLI loads file hooks from the working directory's ``.github/hooks/``.

    Defaults to ``False``: hook definitions checked into the working directory are ignored
    unless you opt in, so a session behaves the same way regardless of which checkout it
    runs in. Unrelated to the SDK callback hooks configured through ``on_pre_tool_use``.
    """

    telemetry: TelemetryConfig
    """OpenTelemetry configuration for the Copilot CLI process."""

    response_format: type[BaseModel] | Mapping[str, Any]
    """Structured output format for the run: a Pydantic model type or a JSON Schema mapping.

    Forwarded to the Copilot SDK as ``response_schema`` so the provider constrains the
    final answer to the schema, and the parsed result is exposed on ``AgentResponse.value``.
    Streaming still yields text; the value is parsed once the stream completes."""

    on_pre_tool_use: PreToolUseHandler
    """Pre-tool-use hook handler for the Copilot SDK.

    Called by the Copilot SDK before any tool is executed. The handler receives a
    ``PreToolUseHookInput`` and a context dict, and returns a ``PreToolUseHookOutput``
    (or ``None`` to defer). Returning ``{"permissionDecision": "ask"}`` routes the
    decision to ``on_permission_request``; ``"allow"`` / ``"deny"`` gate the call
    directly.

    If you do **not** supply this hook, the agent installs a default ``on_pre_tool_use``
    hook that returns ``"ask"`` for ``FunctionTool`` instances declared with
    ``approval_mode="always_require"`` (deferring all other tools), so those tools are
    gated through ``on_permission_request``. If you **do** supply your own hook, it
    takes precedence and **you** are responsible for enforcing approval for any
    ``always_require`` tool; the agent logs a warning naming such tools."""

    on_function_approval: FunctionApprovalCallback
    """Deprecated approval callback for ``FunctionTool`` instances declared with
    ``approval_mode="always_require"``.

    .. deprecated::
        Use ``on_pre_tool_use`` together with ``on_permission_request`` instead.
        When neither this callback nor ``on_pre_tool_use`` is set, the agent
        installs a default ``on_pre_tool_use`` hook that returns ``"ask"`` for
        ``always_require`` tools and routes the decision to ``on_permission_request``.

    When set, this callback is enforced inside the SDK tool-handler before the tool
    runs; a falsy return value denies the call. Setting it emits a
    ``DeprecationWarning``. It is **mutually exclusive** with ``on_pre_tool_use`` —
    setting both raises ``ValueError``."""


OptionsT = TypeVar(
    "OptionsT",
    bound=TypedDict,  # type: ignore[valid-type]
    default="GitHubCopilotOptions",
    covariant=True,
)


class RawGitHubCopilotAgent(ContextProvidersMixin, BaseAgent, Generic[OptionsT]):
    """A GitHub Copilot Agent without telemetry layers.

    This is the core GitHub Copilot agent implementation without OpenTelemetry instrumentation.
    For most use cases, prefer :class:`GitHubCopilotAgent` which includes telemetry support.

    This agent wraps the GitHub Copilot SDK to provide Copilot agentic capabilities
    within the Agent Framework. It supports both streaming and non-streaming responses,
    custom tools, and session management.

    The agent can be used as an async context manager to ensure proper cleanup:

    Examples:
        Basic usage:

        .. code-block:: python

            async with RawGitHubCopilotAgent() as agent:
                response = await agent.run("Hello, world!")
                print(response)

        With explicitly typed options:

        .. code-block:: python

            from agent_framework_github_copilot import RawGitHubCopilotAgent, GitHubCopilotOptions

            agent: RawGitHubCopilotAgent[GitHubCopilotOptions] = RawGitHubCopilotAgent(
                default_options={"model": "claude-sonnet-4", "timeout": 120}
            )
    """

    AGENT_PROVIDER_NAME: ClassVar[str] = "github.copilot"

    def __init__(
        self,
        instructions: str | None = None,
        *,
        client: CopilotClient | None = None,
        id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        context_providers: Sequence[ContextProvider] | None = None,
        middleware: Sequence[AgentMiddlewareTypes] | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        default_options: OptionsT | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize the GitHub Copilot Agent.

        Args:
            instructions: System message for the agent.

        Keyword Args:
            client: Optional pre-configured CopilotClient instance. If not provided,
                a new client will be created using the other parameters.
            id: ID of the RawGitHubCopilotAgent.
            name: Name of the RawGitHubCopilotAgent.
            description: Description of the RawGitHubCopilotAgent.
            context_providers: Context Providers, to be used by the agent.
            middleware: Agent middleware used by the agent.
            tools: Tools to use for the agent. Can be functions
                or tool definition dicts. These are converted to Copilot SDK tools internally.
            default_options: Default options for the agent. Can include cli_path, model,
                timeout, log_level, etc.
            env_file_path: Optional path to .env file for loading configuration.
            env_file_encoding: Encoding of the .env file, defaults to 'utf-8'.

        Raises:
            ValueError: If required configuration is missing or invalid.
        """
        super().__init__(
            id=id,
            name=name,
            description=description,
            context_providers=context_providers,
        )
        self.middleware: list[MiddlewareTypes] | None = list(middleware) if middleware else None

        self._client = client
        self._owns_client = client is None

        # Parse options
        opts: dict[str, Any] = dict(default_options) if default_options else {}

        # Handle instructions - direct parameter takes precedence over default_options.system_message
        self._prepare_system_message(instructions, opts)

        cli_path = opts.pop("cli_path", None)
        model = opts.pop("model", None)
        timeout = opts.pop("timeout", None)
        log_level = opts.pop("log_level", None)
        on_permission_request: PermissionHandlerType | None = opts.pop("on_permission_request", None)
        on_pre_tool_use: PreToolUseHandler | None = opts.pop("on_pre_tool_use", None)
        on_function_approval: FunctionApprovalCallback | None = opts.pop("on_function_approval", None)
        base_directory = opts.pop("base_directory", None)
        telemetry = opts.pop("telemetry", None)

        if on_function_approval is not None and on_pre_tool_use is not None:
            raise ValueError(
                "on_function_approval and on_pre_tool_use cannot both be set. "
                "on_function_approval is deprecated; use on_pre_tool_use together with "
                "on_permission_request instead."
            )

        if on_function_approval is not None:
            warnings.warn(
                "on_function_approval is deprecated and will be removed in a future version. "
                "Use the SDK 'on_pre_tool_use' hook together with 'on_permission_request' instead: "
                "the default 'on_pre_tool_use' hook returns 'ask' for approval_mode='always_require' "
                "tools and routes the decision to 'on_permission_request'.",
                DeprecationWarning,
                stacklevel=2,
            )

        self._settings = load_settings(
            GitHubCopilotSettings,
            env_prefix="GITHUB_COPILOT_",
            cli_path=cli_path,
            model=model,
            timeout=timeout,
            log_level=log_level,
            base_directory=base_directory,
            telemetry=telemetry,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )

        self._tools = normalize_tools(tools)
        _reject_mcp_tools(self._tools)
        self._permission_handler = on_permission_request
        self._on_pre_tool_use: PreToolUseHandler | None = on_pre_tool_use
        self._function_approval_handler: FunctionApprovalCallback | None = on_function_approval
        # Remaining options (e.g. mcp_servers, provider, instruction_directories,
        # skill_directories, disabled_skills, and any other create_session parameter)
        # are forwarded verbatim to the Copilot SDK by _build_session_kwargs.
        self._default_options = opts
        self._started = False
        self._start_lock = asyncio.Lock()
        self._file_hooks_warning_emitted = False

    async def __aenter__(self) -> Self:
        """Start the agent when entering async context."""
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Stop the agent when exiting async context."""
        await self.stop()

    async def start(self) -> None:
        """Start the Copilot client.

        This method initializes the Copilot client and establishes a connection
        to the Copilot CLI server. It is called automatically when using the
        agent as an async context manager.

        Raises:
            AgentException: If the client fails to start or the Copilot CLI is older than the
                minimum supported version.
        """
        if self._started:
            return

        # Only one start may run at a time, so a failed check can't stop a client that another
        # concurrent start has already accepted.
        async with self._start_lock:
            if self._started:
                return

            if self._client is None:
                cli_path = self._settings.get("cli_path") or None
                log_level = self._settings.get("log_level") or None
                base_directory = self._settings.get("base_directory") or None
                telemetry = self._settings.get("telemetry") or None
                if isinstance(telemetry, str):
                    telemetry = _parse_telemetry_config(telemetry)

                client_kwargs: dict[str, Any] = {}
                if cli_path:
                    client_kwargs["connection"] = RuntimeConnection.for_stdio(path=cli_path)
                if log_level:
                    client_kwargs["log_level"] = log_level
                if base_directory:
                    client_kwargs["base_directory"] = base_directory
                if telemetry:
                    client_kwargs["telemetry"] = telemetry
                self._client = CopilotClient(**client_kwargs)

            try:
                await self._client.start()
            except Exception as ex:
                raise AgentException(f"Failed to start GitHub Copilot client: {ex}") from ex

            try:
                await _ensure_supported_cli_version(self._client)
            except BaseException:
                if self._owns_client:
                    with contextlib.suppress(Exception):
                        await self._client.stop()
                raise

            self._started = True

    async def stop(self) -> None:
        """Stop the Copilot client and clean up resources.

        Stops the Copilot client if owned by this agent. The client handles
        session cleanup internally. Called automatically when using the agent
        as an async context manager.
        """
        if self._client and self._owns_client:
            with contextlib.suppress(Exception):
                await self._client.stop()

        self._started = False

    @property
    def default_options(self) -> dict[str, Any]:
        """Expose default options including model from settings.

        Returns a merged dict of ``_default_options`` with the resolved ``model``
        from settings injected under the ``model`` key. This is read by
        :class:`AgentTelemetryLayer` to include the model name in span attributes.
        """
        opts = dict(self._default_options)
        model = self._settings.get("model")
        if model:
            opts["model"] = model
        return opts

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[False] = False,
        session: AgentSession | None = None,
        middleware: Sequence[AgentMiddlewareTypes] | None = None,
        options: OptionsT | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse]: ...

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[True],
        session: AgentSession | None = None,
        middleware: Sequence[AgentMiddlewareTypes] | None = None,
        options: OptionsT | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse]: ...

    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        middleware: Sequence[AgentMiddlewareTypes] | None = None,
        options: OptionsT | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse] | ResponseStream[AgentResponseUpdate, AgentResponse]:
        """Get a response from the agent.

        This method returns the final result of the agent's execution
        as a single AgentResponse object when stream=False. When stream=True,
        it returns a ResponseStream that yields AgentResponseUpdate objects.

        Args:
            messages: The message(s) to send to the agent.

        Keyword Args:
            stream: Whether to stream the response. Defaults to False.
            session: The conversation session associated with the message(s).
            middleware: Not used by this agent directly. Accepted for interface
                compatibility; pass middleware via :class:`GitHubCopilotAgent` which
                forwards it through :class:`AgentTelemetryLayer`.
            options: Runtime options (model, timeout, etc.).
            function_invocation_kwargs: Keyword arguments forwarded to tool invocations.
                Tools receive them through ``FunctionInvocationContext.kwargs`` when they
                declare a ``FunctionInvocationContext`` parameter.
            kwargs: Additional keyword arguments for compatibility with the shared agent
                interface (e.g. compaction_strategy, tokenizer). Not used by this agent.

        Returns:
            When stream=False: An Awaitable[AgentResponse].
            When stream=True: A ResponseStream of AgentResponseUpdate items.

        Raises:
            AgentException: If the request fails.
            MiddlewareException: If a context provider contributes unsupported function middleware.
        """
        if middleware:
            logger.warning(
                "Per-run middleware is not supported by RawGitHubCopilotAgent: the GitHub Copilot SDK "
                "handles tool execution internally, so chat/function middleware cannot be injected into "
                "the tool call path. Use agent-level middleware via the GitHubCopilotAgent constructor instead."
            )
        if stream:
            ctx_holder: dict[str, Any] = {}

            async def _after_run_hook(response: AgentResponse) -> None:
                session_context = ctx_holder.get("session_context")
                sess = ctx_holder.get("session")
                if session_context is not None and sess is not None:
                    session_context._response = response
                    try:
                        await self._run_after_providers(session=sess, context=session_context)
                    except Exception:
                        logger.exception("Error running after_run providers in streaming result hook")

            def _finalize(updates: Sequence[AgentResponseUpdate]) -> AgentResponse:
                response_format: Any = cast(Mapping[str, Any], options or {}).get(
                    "response_format"
                ) or self._default_options.get("response_format")
                if response_format is not None:
                    # The structured value comes from the root agent's answer, so sub-agent updates
                    # (which still stream to the caller) are left out of the final response.
                    updates = [update for update in updates if not getattr(update.raw_representation, "agent_id", None)]
                return AgentResponse.from_updates(updates, output_format_type=response_format)

            return ResponseStream(
                self._stream_updates(
                    messages=messages,
                    session=session,
                    options=options,
                    function_invocation_kwargs=function_invocation_kwargs,
                    _ctx_holder=ctx_holder,
                ),
                finalizer=_finalize,
                result_hooks=[_after_run_hook],
            )
        return self._run_impl(
            messages=messages,
            session=session,
            options=options,
            function_invocation_kwargs=function_invocation_kwargs,
        )

    @staticmethod
    def _parse_usage_details_from_copilot(data: AssistantUsageData) -> UsageDetails | None:
        total_token_count = (
            data.input_tokens + data.output_tokens
            if data.input_tokens is not None and data.output_tokens is not None
            else None
        )
        usage_details = UsageDetails(**{
            key: value
            for key, value in {
                "input_token_count": data.input_tokens,
                "output_token_count": data.output_tokens,
                "total_token_count": total_token_count,
                "cache_read_input_token_count": data.cache_read_tokens,
                "cache_creation_input_token_count": data.cache_write_tokens,
                "reasoning_output_token_count": data.reasoning_tokens,
            }.items()
            if value is not None
        })
        return usage_details or None

    async def _run_impl(
        self,
        messages: AgentRunInputs | None = None,
        *,
        session: AgentSession | None = None,
        options: OptionsT | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
    ) -> AgentResponse:
        """Non-streaming implementation of run."""
        if not self._started:
            await self.start()

        if not session:
            session = self.create_session()

        opts: dict[str, Any] = dict(options) if options else {}
        if "on_function_approval" in opts:
            raise ValueError(
                "on_function_approval is a security-sensitive option and must be set "
                "via default_options at agent construction time. It cannot be overridden "
                "per run."
            )
        if "on_pre_tool_use" in opts and self._function_approval_handler is not None:
            raise ValueError(
                "on_pre_tool_use cannot be combined with the deprecated on_function_approval "
                "(set via default_options). Remove on_function_approval and use on_pre_tool_use "
                "together with on_permission_request instead."
            )
        timeout = opts.get("timeout") or self._settings.get("timeout") or DEFAULT_TIMEOUT_SECONDS
        response_format = opts.get("response_format") or self._default_options.get("response_format")
        response_schema = _to_response_schema(response_format)

        input_messages = normalize_messages(messages)

        session_context = await self._run_before_providers(session=session, input_messages=input_messages, options=opts)

        # Merge provider-contributed tools into runtime_options before session creation.
        if session_context.tools:
            existing = list(opts.get("tools") or [])
            opts["tools"] = existing + list(session_context.tools)

        usage_details: UsageDetails | None = None
        finish_reason: str | None = None
        model: str | None = None

        def usage_event_handler(event: SessionEvent) -> None:
            nonlocal usage_details, finish_reason, model
            if event.type != SessionEventType.ASSISTANT_USAGE:
                return
            if isinstance(event.data, AssistantUsageData):
                parsed_usage_details = self._parse_usage_details_from_copilot(event.data)
                if parsed_usage_details:
                    usage_details = add_usage_details(usage_details, parsed_usage_details)
                event_finish_reason = (
                    "content_filter" if event.data.content_filter_triggered else event.data.finish_reason
                )
                if event_finish_reason:
                    finish_reason = event_finish_reason
                if event.data.model:
                    model = event.data.model
            else:
                logger.warning(
                    "Ignoring GitHub Copilot assistant usage event with unexpected payload type: %s",
                    type(event.data).__name__,
                )

        # Build the prompt from the full set of messages in the session context,
        # so that any context/history provider-injected messages are included.
        context_messages = session_context.get_messages(include_input=True)
        prompt = "\n".join([message.text for message in context_messages])
        if session_context.instructions:
            prompt = "\n".join(session_context.instructions) + "\n" + prompt
        attachments = self._prepare_attachments_for_copilot(context_messages)

        async with self._session_run_scope(
            session,
            streaming=False,
            runtime_options=opts,
            function_invocation_kwargs=function_invocation_kwargs,
        ) as copilot_session:
            unsubscribe = copilot_session.on(usage_event_handler)
            try:
                mark_feature_used(FeatureIndex.GITHUB_COPILOT)
                response_event = await copilot_session.send_and_wait(
                    prompt,
                    attachments=attachments,
                    response_schema=response_schema,
                    timeout=timeout,
                )
            except Exception as ex:
                raise AgentException(f"GitHub Copilot request failed: {ex}") from ex
            finally:
                unsubscribe()

        response_messages: list[Message] = []
        response_id: str | None = None

        # send_and_wait returns only the final ASSISTANT_MESSAGE event;
        # other events (deltas, tool calls) are handled internally by the SDK.
        if response_event and response_event.type == SessionEventType.ASSISTANT_MESSAGE:
            data: Any = response_event.data
            message_id = data.message_id

            if data.content:
                response_messages.append(
                    Message(
                        role="assistant",
                        contents=[Content.from_text(data.content)],
                        message_id=message_id,
                        raw_representation=response_event,
                    )
                )
            response_id = message_id

        response = AgentResponse(
            messages=response_messages,
            response_id=response_id,
            finish_reason=cast(Any, finish_reason),
            usage_details=usage_details,
            additional_properties={"model": model} if model else None,
            response_format=response_format,
        )
        session_context._response = response  # type: ignore[assignment]
        await self._run_after_providers(session=session, context=session_context)
        return response

    async def _stream_updates(
        self,
        messages: AgentRunInputs | None = None,
        *,
        session: AgentSession | None = None,
        options: OptionsT | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        _ctx_holder: dict[str, Any] | None = None,
    ) -> AsyncIterable[AgentResponseUpdate]:
        """Internal method to stream updates from GitHub Copilot.

        Args:
            messages: The message(s) to send to the agent.

        Keyword Args:
            session: The conversation session associated with the message(s).
            options: Runtime options (model, timeout, etc.).
            function_invocation_kwargs: Keyword arguments forwarded to tool invocations.
            _ctx_holder: Internal dict populated with session_context and session
                so that the caller (via a ResponseStream result_hook) can run
                after_run providers without duplicating the updates buffer.

        Yields:
            AgentResponseUpdate items.

        Raises:
            AgentException: If the request fails.
            MiddlewareException: If a context provider contributes unsupported function middleware.
        """
        if not self._started:
            await self.start()

        if not session:
            session = self.create_session()

        opts: dict[str, Any] = dict(options) if options else {}
        if "on_function_approval" in opts:
            raise ValueError(
                "on_function_approval is a security-sensitive option and must be set "
                "via default_options at agent construction time. It cannot be overridden "
                "per run."
            )
        if "on_pre_tool_use" in opts and self._function_approval_handler is not None:
            raise ValueError(
                "on_pre_tool_use cannot be combined with the deprecated on_function_approval "
                "(set via default_options). Remove on_function_approval and use on_pre_tool_use "
                "together with on_permission_request instead."
            )
        response_format = opts.get("response_format") or self._default_options.get("response_format")
        response_schema = _to_response_schema(response_format)

        input_messages = normalize_messages(messages)

        session_context = await self._run_before_providers(session=session, input_messages=input_messages, options=opts)

        # Merge provider-contributed tools into runtime_options before session creation.
        if session_context.tools:
            existing = list(opts.get("tools") or [])
            opts["tools"] = existing + list(session_context.tools)

        # Build the prompt from the full session context so provider-injected messages are included.
        context_messages = session_context.get_messages(include_input=True)
        prompt = "\n".join([message.text for message in context_messages])
        if session_context.instructions:
            prompt = "\n".join(session_context.instructions) + "\n" + prompt
        attachments = self._prepare_attachments_for_copilot(context_messages)

        queue: asyncio.Queue[AgentResponseUpdate | Exception | None] = asyncio.Queue()

        # The request submitted by ``send``. Events are only acted on once this request has started, so
        # the tail of an earlier request (for example one that timed out) cannot supply this run's answer
        # or end it. Without a request ID (legacy runtimes) every event is accepted, as in the SDK waiter.
        request_id: str | None = None
        request_sent = False
        started = False
        pending_events: list[SessionEvent] = []

        def handle_event(event: SessionEvent) -> None:
            if event.type == SessionEventType.ASSISTANT_MESSAGE_DELTA:
                data: Any = event.data
                if data.delta_content:
                    update = AgentResponseUpdate(
                        role="assistant",
                        contents=[Content.from_text(data.delta_content, merge_mode="append")],
                        response_id=data.message_id,
                        message_id=data.message_id,
                        raw_representation=event,
                    )
                    queue.put_nowait(update)
            elif event.type == SessionEventType.ASSISTANT_USAGE:
                if not isinstance(event.data, AssistantUsageData):
                    logger.warning(
                        "Ignoring GitHub Copilot assistant usage event with unexpected payload type: %s",
                        type(event.data).__name__,
                    )
                    return
                usage_details = self._parse_usage_details_from_copilot(event.data)
                finish_reason = "content_filter" if event.data.content_filter_triggered else event.data.finish_reason
                model = event.data.model or None
                if usage_details or finish_reason or model:
                    update = AgentResponseUpdate(
                        contents=[
                            Content.from_usage(
                                usage_details,
                                merge_mode="append",
                                raw_representation=event.data,
                            )
                        ]
                        if usage_details
                        else None,
                        finish_reason=cast(Any, finish_reason),
                        additional_properties={"model": model} if model else None,
                        raw_representation=event,
                    )
                    queue.put_nowait(update)
            elif event.type == SessionEventType.TOOL_EXECUTION_START:
                tool_call_id = getattr(event.data, "tool_call_id", None) or ""
                tool_name = getattr(event.data, "tool_name", None) or ""
                arguments = getattr(event.data, "arguments", None)
                fc = Content.from_function_call(
                    call_id=tool_call_id,
                    name=tool_name,
                    arguments=arguments,
                    hosted=True,
                    merge_mode="replace",
                    raw_representation=event.data,
                )
                update = AgentResponseUpdate(
                    role="assistant",
                    contents=[fc],
                    raw_representation=event,
                )
                queue.put_nowait(update)
            elif event.type == SessionEventType.TOOL_EXECUTION_COMPLETE:
                tool_call_id = getattr(event.data, "tool_call_id", None) or ""
                result_obj = getattr(event.data, "result", None)
                result_text = getattr(result_obj, "content", "") if result_obj else ""
                success = getattr(event.data, "success", None)
                error_val = getattr(event.data, "error", None)
                exception = None
                if success is False and error_val is not None:
                    exception = error_val.message if hasattr(error_val, "message") else str(error_val)
                fr = Content.from_function_result(
                    call_id=tool_call_id,
                    result=result_text or "",
                    exception=exception,
                    raw_representation=event.data,
                )
                update = AgentResponseUpdate(
                    role="tool",
                    contents=[fr],
                    raw_representation=event,
                )
                queue.put_nowait(update)
            elif event.type == SessionEventType.SESSION_IDLE:
                # Only the root agent's final idle ends the run: not a sub-agent's, and not an autopilot
                # idle, which the session leaves before it reaches its actual final state.
                if getattr(event, "agent_id", None):
                    return
                idle_data: Any = event.data
                mode = getattr(idle_data, "mode", None)
                if str(getattr(mode, "value", mode)) == "autopilot":
                    return
                if getattr(idle_data, "aborted", False):
                    queue.put_nowait(AgentException("GitHub Copilot session aborted before response completed"))
                    return
                queue.put_nowait(None)
            elif event.type == getattr(SessionEventType, "SESSION_AUTOPILOT_STOPPED", None):
                stopped_data: Any = event.data
                if not request_id or getattr(stopped_data, "request_id", None) != request_id:
                    return
                reason = getattr(stopped_data, "reason", None)
                if reason == "error":
                    queue.put_nowait(AgentException("GitHub Copilot autopilot request failed"))
                elif reason == "aborted":
                    queue.put_nowait(AgentException("GitHub Copilot session aborted before response completed"))
                else:
                    queue.put_nowait(None)
            elif event.type == SessionEventType.SESSION_ERROR:
                error_data: Any = event.data
                error_msg = error_data.message or "Unknown error"
                queue.put_nowait(AgentException(f"GitHub Copilot session error: {error_msg}"))

        def dispatch_event(event: SessionEvent) -> None:
            nonlocal started
            if not started:
                data: Any = event.data
                if not request_id:
                    started = True
                elif not getattr(event, "agent_id", None):
                    if event.type == SessionEventType.USER_MESSAGE:
                        started = getattr(data, "message_id", None) == request_id
                    elif event.type == SessionEventType.ASSISTANT_MESSAGE:
                        started = getattr(data, "originating_message_id", None) == request_id
                    elif event.type == SessionEventType.SESSION_ERROR:
                        # An error attributed to this request ends it even if it never started.
                        if getattr(data, "originating_message_id", None) != request_id:
                            return
                        started = True
                if not started:
                    return
            handle_event(event)

        def event_handler(event: SessionEvent) -> None:
            if request_sent:
                dispatch_event(event)
            else:
                pending_events.append(event)

        async with self._session_run_scope(
            session,
            streaming=True,
            runtime_options=opts,
            function_invocation_kwargs=function_invocation_kwargs,
        ) as copilot_session:
            if _ctx_holder is not None:
                _ctx_holder["session_context"] = session_context
                _ctx_holder["session"] = session

            unsubscribe = copilot_session.on(event_handler)

            try:
                mark_feature_used(FeatureIndex.GITHUB_COPILOT)
                sent_id = await copilot_session.send(prompt, attachments=attachments, response_schema=response_schema)
                request_id = sent_id if isinstance(sent_id, str) and sent_id else None
                request_sent = True
                for pending_event in pending_events:
                    dispatch_event(pending_event)
                pending_events.clear()

                while (item := await queue.get()) is not None:
                    if isinstance(item, Exception):
                        raise item
                    yield item
            finally:
                unsubscribe()

    async def _run_before_providers(
        self,
        *,
        session: AgentSession,
        input_messages: list[Message],
        options: dict[str, Any],
    ) -> SessionContext:
        """Run before_run on all context providers and return the session context.

        Creates a SessionContext and invokes ``before_run`` on each provider in
        forward order.  ``HistoryProvider`` instances with
        ``load_messages=False`` are skipped.

        Keyword Args:
            session: The conversation session.
            input_messages: The normalized input messages.
            options: Runtime options dict.

        Returns:
            The SessionContext with provider context populated.

        Raises:
            MiddlewareException: If a context provider contributes function middleware,
                which cannot be applied to the SDK-owned tool loop.
        """
        session_context = SessionContext(
            session_id=session.session_id,
            service_session_id=session.service_session_id,
            input_messages=input_messages,
            options=options,
        )

        for provider in self.context_providers:
            if isinstance(provider, HistoryProvider) and not provider.load_messages:
                continue
            await provider.before_run(
                agent=self,
                session=session,
                context=session_context,
                state=session.state.setdefault(provider.source_id, {}),
            )

        if categorize_middleware(session_context.get_middleware())["function"]:
            raise MiddlewareException(
                "GitHubCopilotAgent does not support function middleware contributed by context providers. "
                "Use Agent with a chat client when function middleware is required."
            )

        return session_context

    @staticmethod
    def _prepare_system_message(
        instructions: str | None,
        opts: dict[str, Any],
    ) -> None:
        """Prepare system message configuration in opts.

        If instructions is provided, it takes precedence for content.
        If system_message is also provided, its mode is preserved.
        Modifies opts in place.

        Args:
            instructions: Direct instructions parameter for content.
            opts: Options dictionary to modify.
        """
        opts_system_message = opts.pop("system_message", None)
        if instructions is not None:
            # Use instructions for content, but preserve mode from system_message if provided
            mode = opts_system_message.get("mode", "append") if opts_system_message else "append"
            opts["system_message"] = {"mode": mode, "content": instructions}
        elif opts_system_message is not None:
            opts["system_message"] = opts_system_message

    @staticmethod
    def _prepare_attachments_for_copilot(messages: Sequence[Message]) -> list[Attachment] | None:
        """Convert inline binary message content into Copilot SDK attachments.

        Scans the outgoing messages for ``data`` content (binary payloads such as
        images or documents carried as base64 data URIs) and maps each one to an
        inline ``blob`` attachment understood by the Copilot SDK.

        Only base64 ``data:`` content is forwarded as an attachment. Other content
        is not turned into an attachment: text content is already carried in the
        prompt, while remote URIs (for example ``https://`` links) and malformed or
        non-base64 ``data:`` URIs are skipped -- they are neither attached nor added
        to the prompt.

        Args:
            messages: The messages being sent to the Copilot session.

        Returns:
            A list of Copilot ``Attachment`` objects, or ``None`` when the messages
            contain no attachable binary content.
        """
        attachments: list[Attachment] = []
        for message in messages:
            for content in message.contents:
                if content.type != "data":
                    continue
                try:
                    data_str = _get_data_bytes_as_str(content)
                except ContentError:
                    logger.warning(
                        "Skipping GitHub Copilot attachment with an unsupported data URI; "
                        "only base64-encoded 'data:' URIs can be forwarded as attachments."
                    )
                    continue
                if not data_str:
                    continue
                if not content.media_type:
                    logger.warning(
                        "Dropping GitHub Copilot attachment with no media type; the Copilot SDK "
                        "requires a MIME type for inline binary content."
                    )
                    continue
                blob: BlobAttachment = {
                    "type": "blob",
                    "data": data_str,
                    "mimeType": content.media_type,
                }
                attachments.append(blob)
        return attachments or None

    def _prepare_tools(
        self,
        tools: Sequence[ToolTypes | CopilotTool],
        *,
        agent_session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
    ) -> list[CopilotTool]:
        """Convert Agent Framework tools to Copilot SDK tools.

        Args:
            tools: List of Agent Framework tools.

        Keyword Args:
            agent_session: The conversation session, exposed to tools through their
                ``FunctionInvocationContext``.
            function_invocation_kwargs: Keyword arguments forwarded to tool invocations.

        Returns:
            List of Copilot SDK tools.
        """
        copilot_tools: list[CopilotTool] = []
        parent_service_session_state_keys = _provider_service_session_state_keys(self, self._client)

        for tool in tools:
            if isinstance(tool, CopilotTool):
                copilot_tools.append(tool)
            elif isinstance(tool, FunctionTool):
                copilot_tools.append(
                    self._tool_to_copilot_tool(
                        tool,
                        agent_session=agent_session,
                        function_invocation_kwargs=function_invocation_kwargs,
                        parent_service_session_state_keys=parent_service_session_state_keys,
                    )
                )
            elif isinstance(tool, MutableMapping):
                copilot_tools.append(tool)  # type: ignore[arg-type]
            # Note: Other tool types (e.g., dict-based hosted tools) are skipped

        return copilot_tools

    def _tool_to_copilot_tool(
        self,
        ai_func: FunctionTool,
        *,
        agent_session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        parent_service_session_state_keys: frozenset[str] = frozenset(),
    ) -> CopilotTool:
        """Convert an FunctionTool to a Copilot SDK tool.

        Each invocation receives a ``FunctionInvocationContext`` carrying the run's
        ``function_invocation_kwargs`` and ``agent_session``, so tools that declare a
        ``FunctionInvocationContext`` parameter can read them the same way they do
        with a chat-client-backed agent.

        Approval for tools declared with ``approval_mode="always_require"`` is normally
        enforced by the Copilot SDK's native ``on_pre_tool_use`` hook (see
        :meth:`_build_session_hooks`). When the deprecated ``on_function_approval``
        callback is configured instead, approval is enforced inside this handler for
        backward compatibility. (``on_function_approval`` and ``on_pre_tool_use`` are
        mutually exclusive, so only one mechanism is ever active.)

        Args:
            ai_func: Agent Framework function tool to convert.

        Keyword Args:
            agent_session: Parent agent session passed to the tool.
            function_invocation_kwargs: Runtime keyword arguments forwarded to the tool.
            parent_service_session_state_keys: Provider-owned state declared by the parent agent and client.
        """
        approval_handler = self._function_approval_handler
        enforce = approval_handler is not None and ai_func.approval_mode == "always_require"
        runtime_kwargs = dict(function_invocation_kwargs) if function_invocation_kwargs is not None else {}
        # Mirror the core function loop: approval middleware claims travel in a private kwargs channel and must reach
        # tools only as context metadata, so agent tools that share the session keep parent approval state isolated.
        claim = runtime_kwargs.pop(_PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY, None)
        runtime_kwargs.pop(_PARENT_SERVICE_SESSION_STATE_KEYS_CONTEXT_KEY, None)
        claimed_approval_source_ids: frozenset[str] = (
            cast("frozenset[str]", claim) if isinstance(claim, frozenset) else frozenset()
        )
        parent_approval_source_ids = _tool_approval_source_ids(self.middleware) | claimed_approval_source_ids

        async def handler(invocation: ToolInvocation) -> ToolResult:
            args: dict[str, Any] = invocation.arguments or {}
            try:
                if enforce and not await _resolve_function_approval(approval_handler, ai_func, args):
                    logger.info(
                        "Denying execution of tool '%s' (approval_mode='always_require', "
                        "on_function_approval callback denied).",
                        ai_func.name,
                    )
                    return ToolResult(
                        text_result_for_llm=(
                            f"Tool '{ai_func.name}' requires human approval "
                            "(approval_mode='always_require') and the request was denied."
                        ),
                        result_type="failure",
                        error="approval_denied",
                    )
                context = FunctionInvocationContext(
                    function=ai_func,
                    arguments=args,
                    session=agent_session,
                    kwargs=runtime_kwargs,
                    parent_service_session_state_keys=parent_service_session_state_keys,
                )
                context.metadata[_PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY] = parent_approval_source_ids
                if ai_func.input_model:
                    args_instance = ai_func.input_model(**args)
                    result = await ai_func.invoke(
                        arguments=args_instance, context=context, tool_call_id=invocation.tool_call_id or None
                    )
                else:
                    result = await ai_func.invoke(
                        arguments=args, context=context, tool_call_id=invocation.tool_call_id or None
                    )
                rich = [c for c in result if c.type in ("data", "uri")]
                if rich:
                    logger.warning(
                        "GitHub Copilot does not support rich tool content; "
                        f"dropping {len(rich)} non-text item(s) from '{ai_func.name}'."
                    )
                text = "\n".join(c.text for c in result if c.type == "text" and c.text)
                return ToolResult(
                    text_result_for_llm=text,
                    result_type="success",
                )
            except Exception as e:
                return ToolResult(
                    text_result_for_llm=f"Error: {e}",
                    result_type="failure",
                    error=str(e),
                )

        return CopilotTool(
            name=ai_func.name,
            description=ai_func.description,
            handler=handler,
            parameters=ai_func.parameters(),
        )

    def _build_session_hooks(
        self,
        all_tools: Sequence[ToolTypes | CopilotTool],
        options: Mapping[str, Any],
    ) -> SessionHooks | None:
        """Build the ``SessionHooks`` to pass to the Copilot SDK for this session.

        Approval enforcement for ``FunctionTool`` instances declared with
        ``approval_mode="always_require"`` is delegated to the Copilot SDK's native
        ``on_pre_tool_use`` hook:

        - If the caller supplies their own ``on_pre_tool_use`` handler -- either in
          the SDK-native ``hooks`` dict or through the convenience option (via per-run
          ``options`` or ``default_options``) -- it takes precedence. When both are
          given, the explicit ``hooks`` dict wins for any key it defines and the
          shortcut fills in that key otherwise. A warning names any approval-required
          tool that the caller's pre-tool-use handler is responsible for gating.
        - Otherwise, when any approval-required tool is present, a default hook is
          installed that returns ``"ask"`` for those tools (routing the decision to
          ``on_permission_request``) and defers (``None``) for all other tools.
          Unrelated caller hooks are preserved and do not replace this default.
        - The default hook is **not** installed when the deprecated
          ``on_function_approval`` callback is configured: in that case approval is
          enforced inside the tool handler (see :meth:`_tool_to_copilot_tool`) to
          preserve backward-compatible behavior.
        - When there are no approval-required tools and no caller hooks, ``None`` is
          returned so no hooks are registered.

        Args:
            all_tools: The full set of tools resolved for the session.
            options: The merged session options (``default_options`` overlaid with
                per-run ``options``).

        Returns:
            The hooks to register for the session, or ``None`` if none are needed.
        """
        user_hook: PreToolUseHandler | None = options.get("on_pre_tool_use") or self._on_pre_tool_use
        caller_hooks: SessionHooks | None = options.get("hooks")

        # Combine caller-provided hooks: the SDK-native ``hooks`` dict plus the
        # convenience ``on_pre_tool_use`` shortcut. The explicit dict wins for the
        # keys it defines; the shortcut only fills in ``on_pre_tool_use`` otherwise.
        combined: SessionHooks = {}
        if user_hook is not None:
            combined["on_pre_tool_use"] = user_hook
        if caller_hooks:
            combined.update(caller_hooks)

        approval_required_names = {
            tool.name for tool in all_tools if isinstance(tool, FunctionTool) and tool.approval_mode == "always_require"
        }

        if combined.get("on_pre_tool_use") is not None:
            if approval_required_names:
                logger.warning(
                    "Custom session hooks are configured, so %d approval-required tool(s) (%s) "
                    "will not be automatically gated by GitHubCopilotAgent. The custom hooks are responsible "
                    "for enforcing approval (for example, by returning a 'deny' or 'ask' decision).",
                    len(approval_required_names),
                    ", ".join(sorted(approval_required_names)),
                )
            return combined

        if not approval_required_names:
            return combined or None

        # The deprecated on_function_approval callback enforces approval in the tool
        # handler; don't also install the default ask-hook (which would double-gate).
        if self._function_approval_handler is not None:
            return combined or None

        def default_pre_tool_use(
            hook_input: Mapping[str, Any],
            _context: Mapping[str, str],
        ) -> PreToolUseHookOutput | None:
            tool_name = hook_input.get("toolName")
            if tool_name in approval_required_names:
                return {
                    "permissionDecision": "ask",
                    "permissionDecisionReason": (
                        f"Tool '{tool_name}' is marked as requiring approval (approval_mode='always_require')."
                    ),
                }
            return None

        combined["on_pre_tool_use"] = default_pre_tool_use
        return combined

    def _session_run_lock(self, service_session_id: str) -> asyncio.Lock:
        """Return the lock that serializes runs on one Copilot service session."""
        key = (id(self._client), service_session_id)
        lock = _SESSION_RUN_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _SESSION_RUN_LOCKS[key] = lock
        return lock

    @contextlib.asynccontextmanager
    async def _session_run_scope(
        self,
        agent_session: AgentSession,
        *,
        streaming: bool,
        runtime_options: dict[str, Any],
        function_invocation_kwargs: Mapping[str, Any] | None,
    ) -> AsyncGenerator[CopilotSession]:
        """Open the Copilot session for one run and hold it exclusively until the run ends.

        The Copilot SDK keeps a single session object per service session ID and
        re-registers tools on it on every resume, dispatching tool calls by session ID.
        Tool handlers capture the run's ``function_invocation_kwargs`` and session, so
        an overlapping resume would let one run's tool calls execute with another run's
        context. Runs on the same service session are therefore serialized.

        Args:
            agent_session: The conversation session.

        Keyword Args:
            streaming: Whether to enable streaming for the session.
            runtime_options: Runtime options from run that take precedence.
            function_invocation_kwargs: Keyword arguments forwarded to tool invocations.

        Yields:
            The created or resumed CopilotSession.
        """
        lock: asyncio.Lock | None = None
        service_session_id = agent_session.service_session_id
        if isinstance(service_session_id, str):
            resume_lock = self._session_run_lock(service_session_id)
            await resume_lock.acquire()
            lock = resume_lock
        try:
            copilot_session = await self._get_or_create_session(
                agent_session,
                streaming=streaming,
                runtime_options=runtime_options,
                function_invocation_kwargs=function_invocation_kwargs,
            )
            if lock is None:
                # A newly created service session ID is not known to any other run yet,
                # so this acquire never waits.
                create_lock = self._session_run_lock(copilot_session.session_id)
                await create_lock.acquire()
                lock = create_lock
            yield copilot_session
        finally:
            if lock is not None:
                lock.release()

    async def _get_or_create_session(
        self,
        agent_session: AgentSession,
        streaming: bool = False,
        runtime_options: dict[str, Any] | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
    ) -> CopilotSession:
        """Get an existing session or create a new one for the session.

        Args:
            agent_session: The conversation session.
            streaming: Whether to enable streaming for the session.
            runtime_options: Runtime options from run that take precedence.
            function_invocation_kwargs: Keyword arguments forwarded to tool invocations.

        Returns:
            A CopilotSession instance.

        Raises:
            AgentException: If the session cannot be created.
        """
        if not self._client:
            raise RuntimeError("GitHub Copilot client not initialized. Call start() first.")

        try:
            if agent_session.service_session_id:
                service_session_id = agent_session.service_session_id
                if not isinstance(service_session_id, str):
                    raise AgentException(
                        "GitHubCopilotAgent expects a string service_session_id for session resumption."
                    )
                return await self._resume_session(
                    service_session_id,
                    streaming,
                    runtime_options,
                    agent_session=agent_session,
                    function_invocation_kwargs=function_invocation_kwargs,
                )

            session = await self._create_session(
                streaming,
                runtime_options,
                agent_session=agent_session,
                function_invocation_kwargs=function_invocation_kwargs,
            )
            agent_session.service_session_id = session.session_id
            return session
        except Exception as ex:
            raise AgentException(f"Failed to create GitHub Copilot session: {ex}") from ex

    def _warn_once_about_unloaded_file_hooks(self, session_working_directory: str | None) -> None:
        """Warn once when the effective working directory defines file hooks that will not run.

        Without this the default is silent: hooks simply stop running, with nothing to
        point at the cause. The warning fires at most once per agent so a long-lived agent
        does not repeat it on every run.
        """
        if self._file_hooks_warning_emitted:
            return
        working_directory = _resolve_effective_working_directory(session_working_directory, self._client)
        if not _has_file_hooks(working_directory):
            return
        self._file_hooks_warning_emitted = True
        logger.warning(
            "Not loading the file hooks defined in '%s': GitHubCopilotAgent leaves "
            "enable_file_hooks off so a session behaves the same way in every working "
            "directory. Set enable_file_hooks=True in default_options (or in per-run "
            "options) to run them.",
            working_directory / ".github" / "hooks",
        )

    def _build_session_kwargs(
        self,
        streaming: bool,
        runtime_options: dict[str, Any] | None,
        *,
        agent_session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Assemble keyword arguments for ``create_session`` / ``resume_session``.

        Options are layered: the agent's ``default_options`` first, then per-run
        ``runtime_options`` which override them. Every key is forwarded verbatim to
        the Copilot SDK, so any ``create_session`` parameter is supported without a
        dedicated mapping here (an unknown name surfaces as a ``TypeError`` from the
        SDK). A few keys are handled specially because they need a specific default or
        transforming: ``on_permission_request`` defaults to denying all requests and is
        wrapped so under-specified ``approve-for-session`` decisions are scoped to the
        request that triggered them, ``enable_file_hooks`` defaults to off, ``tools`` are
        merged with the agent's tools and converted to SDK tools, and approval callbacks
        are turned into ``hooks``.

        Forwarding options alone is not an authorization or revocation guarantee for
        capabilities already resident in a resumed SDK/CLI service session. Enforce
        authorization at the MCP service/tool boundary and use a fresh service session
        when narrowing configured capabilities.

        Args:
            streaming: Whether to enable streaming for the session.
            runtime_options: Runtime options that take precedence over default_options.

        Keyword Args:
            agent_session: The conversation session, exposed to tools through their
                ``FunctionInvocationContext``.
            function_invocation_kwargs: Keyword arguments forwarded to tool invocations.

        Returns:
            The keyword arguments to splat into the SDK session factory.
        """
        opts = runtime_options or {}

        # Passthrough layer: agent defaults first, per-run options override.
        kwargs: dict[str, Any] = {**self._default_options, **opts}

        # Merge agent-level tools with any caller-supplied tools (from default_options
        # or per-run options, the latter winning) and convert to SDK tools.
        # Normalize the option-supplied tools the way the constructor does: it converts callables
        # and flattens tool-collection wrappers, which can otherwise hide an MCPTool.
        all_tools = normalize_tools(list(self._tools or []) + list(kwargs.get("tools") or []))
        _reject_mcp_tools(all_tools)
        kwargs["tools"] = (
            self._prepare_tools(
                all_tools,
                agent_session=agent_session,
                function_invocation_kwargs=function_invocation_kwargs,
            )
            if all_tools
            else None
        )

        kwargs["streaming"] = streaming
        # model may already be present from per-run options (merged above); otherwise fall
        # back to the resolved setting (which carries the default_options / env model).
        if not kwargs.get("model"):
            kwargs["model"] = self._settings.get("model") or None
        kwargs["on_permission_request"] = _with_normalized_permission_decisions(
            cast(
                PermissionHandlerType,
                opts.get("on_permission_request") or self._permission_handler or _deny_all_permissions,
            )
        )
        # File hooks let the working directory's checked-in configuration influence what the
        # CLI does on the host, so the agent leaves them off for a consistent session in every
        # checkout. Callers opt in through ``default_options`` or per-run options.
        if kwargs.get("enable_file_hooks") is None:
            kwargs["enable_file_hooks"] = False
            self._warn_once_about_unloaded_file_hooks(kwargs.get("working_directory"))
        kwargs["hooks"] = self._build_session_hooks(all_tools, kwargs)

        # Strip agent-internal and client-level keys that are consumed here or in the
        # run methods (and settings) but are NOT valid create_session parameters, so
        # they don't leak through the passthrough layer and raise TypeError.
        for key in (
            "on_pre_tool_use",
            "on_function_approval",
            "timeout",
            "response_format",
            "cli_path",
            "log_level",
            "base_directory",
            "telemetry",
        ):
            kwargs.pop(key, None)

        return kwargs

    async def _create_session(
        self,
        streaming: bool,
        runtime_options: dict[str, Any] | None = None,
        *,
        agent_session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
    ) -> CopilotSession:
        """Create a new Copilot session.

        Args:
            streaming: Whether to enable streaming for the session.
            runtime_options: Runtime options that take precedence over default_options.

        Keyword Args:
            agent_session: The conversation session, exposed to tools.
            function_invocation_kwargs: Keyword arguments forwarded to tool invocations.
        """
        if not self._client:
            raise RuntimeError("GitHub Copilot client not initialized. Call start() first.")

        return await self._client.create_session(
            **self._build_session_kwargs(
                streaming,
                runtime_options,
                agent_session=agent_session,
                function_invocation_kwargs=function_invocation_kwargs,
            )
        )

    async def _resume_session(
        self,
        session_id: str,
        streaming: bool,
        runtime_options: dict[str, Any] | None = None,
        *,
        agent_session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
    ) -> CopilotSession:
        """Resume an existing Copilot session by ID.

        Args:
            session_id: The session ID to resume.
            streaming: Whether to enable streaming for the session.
            runtime_options: Runtime options that take precedence over default_options.

        Keyword Args:
            agent_session: The conversation session, exposed to tools.
            function_invocation_kwargs: Keyword arguments forwarded to tool invocations.
        """
        if not self._client:
            raise RuntimeError("GitHub Copilot client not initialized. Call start() first.")

        return await self._client.resume_session(
            session_id,
            **self._build_session_kwargs(
                streaming,
                runtime_options,
                agent_session=agent_session,
                function_invocation_kwargs=function_invocation_kwargs,
            ),
        )


class GitHubCopilotAgent(  # type: ignore[misc]
    AgentMiddlewareLayer,
    AgentTelemetryLayer,
    RawGitHubCopilotAgent[OptionsT],
    Generic[OptionsT],
):
    """A GitHub Copilot Agent with agent middleware and telemetry support.

    This is the recommended agent class for most use cases. It includes
    agent middleware and OpenTelemetry-based telemetry for observability,
    with middleware running outside the telemetry span so middleware execution
    time is not captured in traces. For a minimal implementation without these
    layers, use :class:`RawGitHubCopilotAgent`.

    Examples:
        Basic usage:

        .. code-block:: python

            async with GitHubCopilotAgent() as agent:
                response = await agent.run("Hello, world!")
                print(response)

        With explicitly typed options:

        .. code-block:: python

            from agent_framework_github_copilot import GitHubCopilotAgent, GitHubCopilotOptions

            agent: GitHubCopilotAgent[GitHubCopilotOptions] = GitHubCopilotAgent(
                default_options={"model": "claude-sonnet-4-5", "timeout": 120}
            )

        With observability:

        .. code-block:: python

            from agent_framework.observability import configure_otel_providers

            configure_otel_providers()
            async with GitHubCopilotAgent() as agent:
                response = await agent.run("Hello, world!")
    """

    def __init__(
        self,
        instructions: str | None = None,
        *,
        client: CopilotClient | None = None,
        id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        context_providers: Sequence[ContextProvider] | None = None,
        middleware: Sequence[AgentMiddlewareTypes] | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        default_options: OptionsT | None = None,
        env_file_path: str | None = None,
        env_file_encoding: str | None = None,
    ) -> None:
        """Initialize a GitHub Copilot Agent with agent middleware and telemetry.

        Args:
            instructions: System message for the agent.

        Keyword Args:
            client: Optional pre-configured CopilotClient instance. If not provided,
                a new client will be created using the other parameters.
            id: ID of the agent.
            name: Name of the agent.
            description: Description of the agent.
            context_providers: Context providers to be used by the agent.
            middleware: Agent middleware used by the agent.
            tools: Tools to use for the agent. Can be functions or tool definition dicts.
                These are converted to Copilot SDK tools internally.
            default_options: Default options for the agent. Can include cli_path, model,
                timeout, log_level, etc.
            env_file_path: Optional path to .env file for loading configuration.
            env_file_encoding: Encoding of the .env file, defaults to 'utf-8'.
        """
        super().__init__(
            instructions,
            client=client,
            id=id,
            name=name,
            description=description,
            context_providers=context_providers,
            middleware=middleware,
            tools=tools,
            default_options=default_options,
            env_file_path=env_file_path,
            env_file_encoding=env_file_encoding,
        )
