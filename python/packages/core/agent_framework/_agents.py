# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import logging
import re
import sys
import warnings
from collections.abc import AsyncIterable, Awaitable, Callable, Mapping, MutableMapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from copy import deepcopy
from functools import partial
from inspect import isawaitable
from itertools import chain
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Generic,
    Literal,
    Protocol,
    Self,
    TypedDict,
    cast,
    overload,
    runtime_checkable,
)
from uuid import uuid4

from ._clients import BaseChatClient, SupportsChatGetResponse
from ._docstrings import apply_layered_docstring
from ._middleware import (
    AgentMiddlewareLayer,
    FunctionInvocationContext,
    MiddlewareTypes,
    _as_middleware_list,  # pyright: ignore[reportPrivateUsage]
    _copy_middleware_sequence,  # pyright: ignore[reportPrivateUsage]
    _select_run_level_tools,  # pyright: ignore[reportPrivateUsage]
    categorize_middleware,
)
from ._serialization import SerializationMixin
from ._sessions import (
    AgentSession,
    ContextProvider,
    HistoryProvider,
    InMemoryHistoryProvider,
    PerServiceCallHistoryPersistingMiddleware,
    ServiceSessionId,
    SessionContext,
    _adopt_run_persistence_gate_claim,  # pyright: ignore[reportPrivateUsage]
    _capture_file_history_states,  # pyright: ignore[reportPrivateUsage]
    _defer_run_persistence,  # pyright: ignore[reportPrivateUsage]
    _normalize_service_continuation,  # pyright: ignore[reportPrivateUsage]
    _run_identity_scope,  # pyright: ignore[reportPrivateUsage]
    _set_service_continuation,  # pyright: ignore[reportPrivateUsage]
    filter_new_messages,
    is_local_history_conversation_id,
)
from ._telemetry import FeatureIndex, mark_feature_used
from ._types import (
    _EVALUATION_TOOLS_METADATA_KEY,  # pyright: ignore[reportPrivateUsage]
    AgentResponse,
    AgentResponseUpdate,
    AgentRunInputs,
    ChatResponse,
    ChatResponseUpdate,
    ContinuationToken,
    Message,
    ResponseStream,
    _append_instructions,  # pyright: ignore[reportPrivateUsage]
    _build_agent_response_from_chat_response,  # pyright: ignore[reportPrivateUsage]
    _capture_evaluation_tools,  # pyright: ignore[reportPrivateUsage]
    _copy_operation_state,  # pyright: ignore[reportPrivateUsage]
    map_chat_to_agent_update,
    normalize_messages,
)
from .exceptions import (
    AgentInvalidRequestException,
    AgentInvalidResponseException,
    ToolExecutionException,
    UserInputRequiredException,
)
from .observability import AgentTelemetryLayer

if sys.version_info >= (3, 13):
    from typing import TypeVar  # pragma: no cover
    from warnings import deprecated  # pragma: no cover
else:
    from typing_extensions import TypeVar, deprecated  # pragma: no cover

if TYPE_CHECKING:
    from collections.abc import Collection

    from mcp import types
    from mcp.server.lowlevel import Server
    from pydantic import BaseModel

    from ._compaction import CompactionStrategy, TokenizerProtocol
    from ._mcp import MCPTool
    from ._tools import FunctionTool, ToolTypes
    from ._types import ChatOptions

logger = logging.getLogger("agent_framework")

# AgentLoopMiddleware stamps this key into the run options while a loop
# iteration is running, so providers scoped to the whole user turn
# (``after_run_once_per_turn``) skip their per-iteration ``after_run`` and only
# fire once at the loop boundary. It rides the run's options rather than a
# context variable: options reach only the runs the loop itself drives, so a
# nested ``agent.run()`` (fresh options, its own session) keeps its own turn,
# and nothing leaks into the caller's context while a stream is paused.
_LOOP_ITERATION_TOKEN_KEY = "_agent_loop_iteration"  # nosec B105 - a context-options key, not a credential  # ruff: ignore[hardcoded-password-string]
_DELEGATED_STATE_MISSING = object()
_PREPARED_PER_SERVICE_CALL_HISTORY_CONTEXT_KEY = "_agent_framework_prepared_per_service_call_history"


def _tool_approval_source_ids(middleware: Sequence[MiddlewareTypes] | None) -> frozenset[str]:
    """Return session-state keys owned by ToolApprovalMiddleware instances."""
    if not middleware:
        return frozenset()

    from ._harness._tool_approval import ToolApprovalMiddleware

    return frozenset(item.source_id for item in middleware if isinstance(item, ToolApprovalMiddleware))


def _provider_service_session_state_keys(agent: object) -> frozenset[str]:
    """Return provider-owned session-state keys declared by an agent or its client."""
    keys: set[str] = set()
    # A generic Agent can use a provider client that persists its own continuation state.
    for owner in (agent, getattr(agent, "client", None)):
        declared = getattr(owner, "service_session_state_keys", ())
        if isinstance(declared, (list, tuple, set, frozenset)):
            keys.update(key for key in cast("Collection[Any]", declared) if isinstance(key, str))
    return frozenset(keys)


def _caller_stacklevel() -> int:
    """Return the warnings stacklevel of the first frame outside agent and layer constructors.

    Legacy agent classes reach ``BaseAgent.__init__`` through a varying number of layer and provider
    ``__init__`` frames, so a fixed stacklevel would attribute the warning to framework code, where
    default warning filters hide ``DeprecationWarning``.
    """
    frame = sys._getframe(2)  # pyright: ignore[reportPrivateUsage]  # caller of BaseAgent.__init__ (stacklevel 2)
    level = 2
    while frame is not None and frame.f_code.co_name == "__init__":
        frame = frame.f_back
        level += 1
    return level


def _merge_delegated_session_state(
    parent_state: MutableMapping[str, Any],
    initial_child_state: Mapping[str, Any],
    final_child_state: Mapping[str, Any],
    *,
    excluded_keys: frozenset[str],
) -> None:
    """Merge child application-state changes without copying framework continuation state."""
    for key, initial_value in initial_child_state.items():
        if key in excluded_keys or key in final_child_state:
            continue
        if parent_state.get(key, _DELEGATED_STATE_MISSING) is initial_value:
            parent_state.pop(key, None)

    for key, final_value in final_child_state.items():
        if key in excluded_keys:
            continue
        initial_value = initial_child_state.get(key, _DELEGATED_STATE_MISSING)
        if initial_value is _DELEGATED_STATE_MISSING or final_value is not initial_value:
            parent_state[key] = final_value


if TYPE_CHECKING:
    ResponseModelBoundT = TypeVar("ResponseModelBoundT", bound=BaseModel)
else:
    ResponseModelBoundT = TypeVar("ResponseModelBoundT", bound=Any)
OptionsCoT = TypeVar(
    "OptionsCoT",
    bound=TypedDict,  # type: ignore[valid-type]
    default="ChatOptions[None]",
    covariant=True,
)


def _append_unique_tools(
    existing_tools: list[ToolTypes],
    new_tools: Sequence[ToolTypes],
    *,
    duplicate_error_message: str | None = None,
) -> list[ToolTypes]:
    from ._tools import _append_unique_tools as append_unique_tools  # pyright: ignore[reportPrivateUsage]

    return append_unique_tools(
        existing_tools,
        new_tools,
        duplicate_error_message=duplicate_error_message,
    )


def _normalize_tools(
    tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None,
) -> list[ToolTypes]:
    from ._tools import normalize_tools

    return normalize_tools(tools)


def _get_tool_name(tool: Any) -> str | None:  # pyright: ignore[reportUnusedFunction]
    from ._tools import _get_tool_name as get_tool_name  # pyright: ignore[reportPrivateUsage]

    return get_tool_name(tool)


def _merge_options(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Merge two options dicts, with override values taking precedence.

    ``None`` is treated as "unset": ``None`` overrides are skipped so they don't clobber a base
    value, and the merged result is stripped of any remaining ``None`` values in a final pass so
    unset options are never forwarded (e.g. an unset ``store`` is left for the service to default).

    Args:
        base: The base options dict.
        override: The override options dict (values take precedence).

    Returns:
        A new merged options dict containing no ``None`` values.
    """
    result = dict(base)

    for key, value in override.items():
        if value is None:
            continue
        if key == "tools" and (result.get("tools") or value):
            base_tools = _normalize_tools(result.get("tools"))
            override_tools = _normalize_tools(value)
            result["tools"] = _append_unique_tools(
                list(base_tools),
                override_tools,
                duplicate_error_message="Tool names must be unique.",
            )
        elif key == "logit_bias" and result.get("logit_bias"):
            # Merge logit_bias dicts
            result["logit_bias"] = {**result["logit_bias"], **value}
        elif key == "metadata" and result.get("metadata"):
            # Merge metadata dicts
            result["metadata"] = {**result["metadata"], **value}
        elif key == "instructions" and result.get("instructions"):
            # Concatenate instructions, preserving provider-native structured values
            result["instructions"] = _append_instructions(result["instructions"], value)
        else:
            result[key] = value
    return {key: value for key, value in result.items() if value is not None}


def _sanitize_agent_name(agent_name: str | None) -> str | None:
    """Sanitize agent name for use as a function name.

    Replaces spaces and special characters with underscores to create
    a valid Python identifier.

    Args:
        agent_name: The agent name to sanitize.

    Returns:
        The sanitized agent name with invalid characters replaced by underscores.
        If the input is None, returns None.
        If sanitization results in an empty string (e.g., agent_name="@@@"), returns "agent" as a default.
    """
    if agent_name is None:
        return None

    # Replace any character that is not alphanumeric or underscore with underscore
    sanitized = re.sub(r"[^a-zA-Z0-9_]", "_", agent_name)

    # Replace multiple consecutive underscores with a single underscore
    sanitized = re.sub(r"_+", "_", sanitized)

    # Remove leading/trailing underscores
    sanitized = sanitized.strip("_")

    # Handle empty string case
    if not sanitized:
        return "agent"

    # Prefix with underscore if the sanitized name starts with a digit
    if sanitized and sanitized[0].isdigit():
        sanitized = f"_{sanitized}"

    return sanitized


class _RunContext(TypedDict):
    session: AgentSession | None
    session_context: SessionContext
    input_messages: Sequence[Message]
    session_messages: Sequence[Message]
    agent_name: str
    suppress_response_id: bool
    chat_options: MutableMapping[str, Any]
    evaluation_tools: dict[str, dict[str, Any]]
    compaction_strategy: CompactionStrategy | None
    tokenizer: TokenizerProtocol | None
    client_kwargs: Mapping[str, Any]
    function_invocation_kwargs: Mapping[str, Any]


# region Agent Protocol


@runtime_checkable
class SupportsAgentRun(Protocol):
    """A protocol for an agent that can be invoked.

    This protocol defines the interface that all agents must implement,
    including properties for identification and methods for execution.

    Note:
        Protocols use structural subtyping (duck typing). Classes don't need
        to explicitly inherit from this protocol to be considered compatible.
        This allows you to create completely custom agents without using
        any Agent Framework base classes.

    Examples:
        .. code-block:: python

            from agent_framework import SupportsAgentRun


            # Any class implementing the required methods is compatible
            # No need to inherit from SupportsAgentRun or use any framework classes
            class CustomAgent:
                def __init__(self):
                    self.id = "custom-agent-001"
                    self.name = "Custom Agent"
                    self.description = "A fully custom agent implementation"

                async def run(self, messages=None, *, stream=False, session=None, **kwargs):
                    if stream:
                        # Your custom streaming implementation
                        async def _stream():
                            from agent_framework import AgentResponseUpdate

                            yield AgentResponseUpdate()

                        return _stream()
                    else:
                        # Your custom implementation
                        from agent_framework import AgentResponse

                        return AgentResponse(messages=[], response_id="custom-response")

                def create_session(self, *, session_id: str | None = None):
                    from agent_framework import AgentSession

                    return AgentSession(session_id=session_id)

                def get_session(
                    self,
                    service_session_id: str | ServiceSessionId,
                    *,
                    session_id: str | None = None,
                ):
                    from agent_framework import AgentSession

                    return AgentSession(service_session_id=service_session_id, session_id=session_id)


            # Verify the instance satisfies the protocol
            instance = CustomAgent()
            assert isinstance(instance, SupportsAgentRun)
    """

    id: str
    name: str | None
    description: str | None

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[False] = ...,
        session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[AgentResponse[Any]]:
        """Get a response from the agent (non-streaming)."""
        ...

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[True],
        session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
        """Get a streaming response from the agent."""
        ...

    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[AgentResponse[Any]] | ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
        """Get a response from the agent.

        This method can return either a complete response or stream partial updates
        depending on the stream parameter. Streaming returns a ResponseStream that
        can be iterated for updates and finalized for the full response.

        Args:
            messages: The message(s) to send to the agent.

        Keyword Args:
            stream: Whether to stream the response. Defaults to False. Streams
                may include response metadata updates without message contents.
            session: The conversation session associated with the message(s).
            function_invocation_kwargs: Keyword arguments forwarded to tool invocation.
            client_kwargs: Additional client-specific keyword arguments.

        Returns:
            When stream=False: An AgentResponse with the final result.
            When stream=True: A ResponseStream of AgentResponseUpdate items with
                ``get_final_response()`` for the final AgentResponse.
        """
        ...

    def create_session(self, *, session_id: str | None = None) -> AgentSession:
        """Creates a new conversation session."""
        ...

    def get_session(
        self,
        service_session_id: str | ServiceSessionId,
        *,
        session_id: str | None = None,
    ) -> AgentSession:
        """Gets or creates a session for a service-managed session ID."""
        ...


# region BaseAgent


class ContextProvidersMixin:
    """Mixin for agents that run context providers.

    Add this mixin before :class:`BaseAgent` in the bases of an agent that calls
    ``before_run`` and ``after_run`` on its context providers. It stores the providers in
    ``context_providers`` and provides ``_run_after_providers``.

    Examples:
        .. code-block:: python

            from agent_framework import BaseAgent, ContextProvidersMixin


            class MyAgent(ContextProvidersMixin, BaseAgent):
                async def run(self, messages=None, *, stream=False, session=None, **kwargs):
                    # Call provider.before_run(...) for each provider in self.context_providers,
                    # then run the agent and call self._run_after_providers(...).
                    ...


            agent = MyAgent(name="my-agent", context_providers=[my_provider])
    """

    require_per_service_call_history_persistence: bool = False

    def __init__(
        self,
        *,
        context_providers: Sequence[ContextProvider] | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize the context providers.

        Keyword Args:
            context_providers: Context providers to include during agent invocation.
            kwargs: Keyword arguments passed to the next class in the MRO.
        """
        self.context_providers: list[ContextProvider] = list(context_providers or [])
        super().__init__(**kwargs)

    async def _run_after_providers(
        self,
        *,
        session: AgentSession | None,
        context: SessionContext,
        only_per_turn: bool = False,
        file_history_states: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Run after_run on all context providers in reverse order.

        When an egress-enforcement gate is active for this run (see
        ``_sessions._defer_run_persistence``), the provider work is deferred to the gate
        owner so denied or transformed content never becomes durable ahead of its
        verdict. The gate owner resets the gate before executing deferred callables, so
        the re-entrant call below runs inline.

        Keyword Args:
            session: The conversation session.
            context: The invocation context with response populated.
            only_per_turn: When True, run only providers that opted into
                once-per-turn semantics (``after_run_once_per_turn``); used by
                AgentLoopMiddleware when a loop ends. When False, those
                providers are skipped while a loop iteration is in progress.
            file_history_states: File history visibility states captured before deferral.
        """
        if file_history_states is None:
            file_history_states = _capture_file_history_states(session, self.context_providers)
            if _defer_run_persistence(
                partial(
                    self._run_after_providers,
                    session=session,
                    context=context,
                    only_per_turn=only_per_turn,
                    file_history_states=file_history_states,
                )
            ):
                return
        provider_session = session
        if provider_session is None and self.context_providers:
            provider_session = AgentSession()

        # When per-service-call persistence is enabled, the per-service-call middleware owns
        # HistoryProvider persistence (in both the local and service-managed cases), so skip
        # them on the once-per-run path to avoid double persistence.
        # getattr keeps the deprecated BaseAgent fallback working for agents without this mixin.
        per_service_call_history_required = getattr(
            self, "require_per_service_call_history_persistence", False
        ) and any(isinstance(provider, HistoryProvider) for provider in self.context_providers)
        # The loop stamps the runs it drives via their options; anything else
        # (nested run, caller-side run while a stream is paused) is its own turn.
        in_loop_iteration = context.options.get(_LOOP_ITERATION_TOKEN_KEY) is not None
        for provider in reversed(self.context_providers):
            if per_service_call_history_required and isinstance(provider, HistoryProvider):
                continue
            once_per_turn = getattr(provider, "after_run_once_per_turn", False)
            if only_per_turn and not once_per_turn:
                continue
            if in_loop_iteration and once_per_turn:
                continue
            if provider_session is None:
                raise RuntimeError("Provider session must be available when context providers are configured.")
            await provider.after_run(
                agent=self,  # type: ignore[arg-type]
                session=provider_session,
                context=context,
                state=(
                    file_history_states[provider.source_id]
                    if provider.source_id in file_history_states
                    else provider_session.state.setdefault(provider.source_id, {})
                ),
            )
            if isinstance(provider, HistoryProvider) and provider.store_inputs:
                from ._tools import (
                    _clear_pending_function_settlement,  # pyright: ignore[reportPrivateUsage]
                    _pending_function_settlement_results_are_present,  # pyright: ignore[reportPrivateUsage]
                )

                if _pending_function_settlement_results_are_present(
                    provider_session,
                    context.get_messages(include_input=True, include_response=True),
                ):
                    _clear_pending_function_settlement(provider_session)
        if provider_session is not None and not only_per_turn:
            from ._tools import _drop_committed_function_settlement  # pyright: ignore[reportPrivateUsage]

            _drop_committed_function_settlement(provider_session)


class BaseAgent(SerializationMixin):
    """Base class for all Agent Framework agents.

    This is the minimal base class without middleware or telemetry layers.
    For most use cases, prefer :class:`Agent` which includes all standard layers.

    This class provides identity and session management for agent implementations.
    Agents that run context providers combine it with :class:`ContextProvidersMixin`.
    Agents that apply agent middleware combine it with :class:`AgentMiddlewareLayer`.

    Note:
        BaseAgent cannot be instantiated directly as it doesn't implement the
        ``run()`` and other methods required by SupportsAgentRun.
        Use a concrete implementation like Agent or create a subclass.

    Examples:
        .. code-block:: python

            from agent_framework import BaseAgent, AgentSession, AgentResponse


            # Create a concrete subclass that implements the protocol
            class SimpleAgent(BaseAgent):
                async def run(
                    self,
                    messages=None,
                    *,
                    stream=False,
                    session=None,
                    function_invocation_kwargs=None,
                    client_kwargs=None,
                ):
                    if stream:

                        async def _stream():
                            # Custom streaming implementation
                            yield AgentResponseUpdate()

                        return _stream()
                    else:
                        # Custom implementation
                        return AgentResponse(messages=[], response_id="simple-response")


            # Now instantiate the concrete subclass
            agent = SimpleAgent(name="my-agent", description="A simple agent implementation")

            # Create with specific ID and additional properties
            agent = SimpleAgent(
                id="custom-id-123",
                name="configured-agent",
                description="An agent with custom configuration",
                additional_properties={"version": "1.0", "environment": "production"},
            )

            # Access agent properties
            print(agent.id)  # Custom or auto-generated UUID
    """

    DEFAULT_EXCLUDE: ClassVar[set[str]] = {"additional_properties"}
    require_per_service_call_history_persistence: bool = False

    def __init__(
        self,
        *,
        id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
        context_providers: Sequence[ContextProvider] | None = None,
        middleware: Sequence[MiddlewareTypes] | None = None,
    ) -> None:
        """Initialize a BaseAgent instance.

        Keyword Args:
            id: The unique identifier of the agent. If no id is provided,
                a new UUID will be generated.
            name: The name of the agent, can be None.
            description: The description of the agent.
            additional_properties: Additional properties set on the agent.
            context_providers: Deprecated. Add :class:`ContextProvidersMixin` to the agent class instead.
                Kept for agent classes written before the mixin existed.
            middleware: Deprecated. Add :class:`AgentMiddlewareLayer` to the agent class, or store
                middleware on the agent class itself. Kept for agent classes written before this change.
        """
        if id is None:
            id = str(uuid4())
        self.id = id
        self.name = name
        self.description = description
        self.additional_properties: dict[str, Any] = cast(dict[str, Any], additional_properties or {})
        # Compatibility for agent classes, including older published provider packages, that rely on
        # BaseAgent storing these values. Remove in the next major version.
        if not isinstance(self, ContextProvidersMixin):
            if context_providers:
                warnings.warn(
                    "Passing context_providers to BaseAgent is deprecated and will be removed in the next major "
                    "version. Add ContextProvidersMixin to the agent class, or upgrade the package that provides "
                    "the agent.",
                    DeprecationWarning,
                    stacklevel=_caller_stacklevel(),
                )
            self.context_providers: list[ContextProvider] = list(context_providers or [])
        if middleware:
            warnings.warn(
                "Passing middleware to BaseAgent is deprecated and will be removed in the next major version. "
                "Add AgentMiddlewareLayer to the agent class, or upgrade the package that provides the agent.",
                DeprecationWarning,
                stacklevel=_caller_stacklevel(),
            )
        self.middleware: list[MiddlewareTypes] | None = (
            _copy_middleware_sequence(middleware) if middleware is not None else None
        )

    async def _run_after_providers(
        self,
        *,
        session: AgentSession | None,
        context: SessionContext,
        only_per_turn: bool = False,
        file_history_states: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Run after_run on context providers for agents without :class:`ContextProvidersMixin`.

        Deprecated compatibility path for agent classes, including older published provider packages,
        that call this method on BaseAgent. Remove in the next major version.
        """
        # Warn only when providers are configured, so older agents that call this on every run stay quiet.
        if getattr(self, "context_providers", None):
            warnings.warn(
                "BaseAgent._run_after_providers is deprecated and will be removed in the next major version. "
                "Add ContextProvidersMixin to the agent class, or upgrade the package that provides the agent.",
                DeprecationWarning,
                stacklevel=2,
            )
        await ContextProvidersMixin._run_after_providers(  # pyright: ignore[reportPrivateUsage]
            cast("ContextProvidersMixin", self),
            session=session,
            context=context,
            only_per_turn=only_per_turn,
            file_history_states=file_history_states,
        )

    def create_session(self, *, session_id: str | None = None) -> AgentSession:
        """Create a new lightweight session.

        This will be used by an agent to hold the persisted session.
        This depends on the service used, in some cases, or with store=True
        this will add the ``service_session_id`` based on the response,
        which is then fed back to the API on the next call.

        In other cases, if there is a HistoryProvider setup in the agent,
        that is used and it can store state in the session.

        If there is no HistoryProvider and store=False or the default of a service is False.
        Then a ``InMemoryHistoryProvider`` instance is added to the agent and used with the session automatically.
        The ``InMemoryHistoryProvider`` stores the messages as `state` in the session by default.

        Keyword Args:
            session_id: Optional session ID (generated if not provided).

        Returns:
            A new AgentSession instance.
        """
        return AgentSession(session_id=session_id)

    def get_session(
        self,
        service_session_id: str | ServiceSessionId,
        *,
        session_id: str | None = None,
    ) -> AgentSession:
        """Get a session for a service-managed session ID.

        Only use this to create a session continuing that session id from a service.
        Otherwise use ``create_session``.

        Args:
            service_session_id: The service-managed session ID.

        Keyword Args:
            session_id: Optional local session ID (generated if not provided).

        Returns:
            A new AgentSession instance with service_session_id set.
        """
        return AgentSession(session_id=session_id, service_session_id=service_session_id)

    def _get_chat_conversation_id(self, session: AgentSession | None) -> str | None:
        """Get the chat conversation id to forward to generic chat clients.

        Args:
            session: The active session for this run.

        Returns:
            The conversation id when it is a string, otherwise None.

        Raises:
            AgentInvalidRequestException: If the session contains a structured
                service_session_id that this generic chat path cannot forward.
        """
        service_session_id = session.service_session_id if session is not None else None
        if service_session_id is None:
            return None
        if isinstance(service_session_id, str):
            return service_session_id
        raise AgentInvalidRequestException(
            "This agent expects a string service_session_id for provider conversation continuation. "
            "Received a structured service_session_id; use a compatible agent/session shape for this provider."
        )

    def _get_otel_conversation_id(self, session: AgentSession | None) -> str | None:
        """Get the OTel conversation id for ``gen_ai.conversation.id``.

        Args:
            session: The active session for this run.

        Returns:
            A string conversation id, or None when no string id is available.
        """
        service_session_id = session.service_session_id if session else None
        return service_session_id if isinstance(service_session_id, str) else None

    @deprecated(
        "BaseAgent.as_tool() is deprecated and will be removed in the next major version. "
        "Call the agent from your own function tool, for example a function decorated with @tool "
        "that returns (await agent.run(task)).text, or use a workflow for delegated work that needs "
        "approvals, human input, durable state, or a shared conversation. "
        "See https://github.com/microsoft/agent-framework/issues/8950.",
        category=DeprecationWarning,
    )
    def as_tool(
        self,
        *,
        name: str | None = None,
        description: str | None = None,
        arg_name: str = "task",
        arg_description: str | None = None,
        approval_mode: Literal["always_require", "never_require"] = "never_require",
        stream_callback: Callable[[AgentResponseUpdate], Awaitable[None] | None] | None = None,
        propagate_session: bool = False,
    ) -> FunctionTool:
        """Create a FunctionTool that wraps this agent.

        .. deprecated::
            ``as_tool()`` is deprecated and will be removed in the next major version. Call the agent
            from your own function tool, or use a workflow when the delegated work needs approvals,
            human input, durable state, or a shared conversation. See
            https://github.com/microsoft/agent-framework/issues/8950.

        Keyword Args:
            name: The name for the tool. If None, uses the agent's name.
            description: The description for the tool. If None, uses the agent's description or empty string.
            arg_name: The name of the function argument (default: "task").
            arg_description: The description for the function argument.
                If None, defaults to "Task for {tool_name}".
            approval_mode: Whether this delegated tool requires approval before execution.
            stream_callback: Optional callback for streaming responses. If provided, uses run(..., stream=True).
            propagate_session: If True, the parent agent's session is forwarded
                to this sub-agent's ``run()`` call. Application-state changes
                propagate back to the parent, while framework approval continuation
                state and provider-owned service session state remain isolated.
                Defaults to False. The sub-agent always receives an AgentSession
                so session-backed middleware can run. When False, that session is
                private to this invocation.

        Returns:
            A FunctionTool that can be used as a tool by other agents.

        Note:
            Child function approvals are not propagated into the calling agent.
            Configure ToolApprovalMiddleware with runtime auto-approval rules on
            the child for immediate policy decisions. Use a workflow when approval
            is interactive, delayed, or durable.

            When parent and child both use ToolApprovalMiddleware with
            ``propagate_session=True``, configure distinct middleware ``source_id``
            values, whether the parent middleware is set on the agent or passed to a
            single run. The delegated call raises ToolExecutionException before running
            the child when their shared session-state keys overlap.

            Direct or custom-loop invocation with ``propagate_session=True`` must set
            :attr:`FunctionInvocationContext.parent_service_session_state_keys` when
            the parent session is non-empty. Automatic function calling supplies it.

            ``WorkflowAgent.as_tool()`` is not supported, because every caller of
            the tool would share the state of one workflow.

        Examples:
            .. code-block:: python

                from agent_framework import Agent

                # Create an agent
                agent = Agent(client=client, name="research-agent", description="Performs research tasks")

                # Convert the agent to a tool (independent session)
                research_tool = agent.as_tool()

                # Convert the agent to a tool (shared session with parent)
                research_tool = agent.as_tool(propagate_session=True)

                # Use the tool with another agent
                coordinator = Agent(client=client, name="coordinator", tools=research_tool)
        """
        return self._as_tool(
            name=name,
            description=description,
            arg_name=arg_name,
            arg_description=arg_description,
            approval_mode=approval_mode,
            stream_callback=stream_callback,
            propagate_session=propagate_session,
        )

    def _as_tool(
        self,
        *,
        name: str | None = None,
        description: str | None = None,
        arg_name: str = "task",
        arg_description: str | None = None,
        approval_mode: Literal["always_require", "never_require"] = "never_require",
        stream_callback: Callable[[AgentResponseUpdate], Awaitable[None] | None] | None = None,
        propagate_session: bool = False,
    ) -> FunctionTool:
        """Create the FunctionTool behind ``as_tool()`` and ``as_mcp_server()`` without a deprecation warning."""
        # Verify that self implements SupportsAgentRun
        if not isinstance(self, SupportsAgentRun):
            raise TypeError(f"Agent {self.__class__.__name__} must implement SupportsAgentRun to be used as a tool")

        tool_name = name or _sanitize_agent_name(self.name)
        if tool_name is None:
            raise ValueError("Agent tool name cannot be None. Either provide a name parameter or set the agent's name.")
        tool_description = description or self.description or ""
        argument_description = arg_description or f"Task for {tool_name}"

        input_schema = {
            "type": "object",
            "properties": {
                arg_name: {
                    "type": "string",
                    "description": argument_description,
                }
            },
            "required": [arg_name],
            "additionalProperties": False,
        }

        async def _agent_wrapper(ctx: FunctionInvocationContext, **kwargs: Any) -> str:
            """Wrapper function that calls the agent.

            Args:
                ctx: the function invocation context used
                **kwargs: only used to dynamically load the argument that is defined for this tool.
            """
            parent_session = ctx.session
            session = AgentSession()
            child_approval_source_ids = _tool_approval_source_ids(getattr(self, "middleware", None))
            parent_approval_source_ids: frozenset[str] = frozenset()
            parent_service_session_state_keys: frozenset[str] = frozenset()

            if propagate_session and parent_session is not None:
                from ._tools import _PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY  # pyright: ignore[reportPrivateUsage]

                # A custom loop can bypass the framework seam that identifies the parent provider's state.
                # Refuse a non-empty shared session rather than guessing which keys are safe to delegate.
                if ctx.parent_service_session_state_keys is None:
                    if parent_session.state:
                        raise ToolExecutionException(
                            f"Agent tool {tool_name!r} cannot safely propagate a non-empty parent session because "
                            "the invocation path did not provide parent provider-owned session state keys. "
                            "Use the automatic function-calling loop, set "
                            "FunctionInvocationContext.parent_service_session_state_keys in a custom loop, "
                            "or set propagate_session=False."
                        )
                else:
                    parent_service_session_state_keys = ctx.parent_service_session_state_keys
                raw_parent_approval_source_ids = ctx.metadata.get(_PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY)
                parent_approval_source_ids = (
                    cast("frozenset[str]", raw_parent_approval_source_ids)
                    if isinstance(raw_parent_approval_source_ids, frozenset)
                    else frozenset()
                )
                overlapping_source_ids = child_approval_source_ids.intersection(parent_approval_source_ids)
                if overlapping_source_ids:
                    formatted_source_ids = ", ".join(repr(source_id) for source_id in sorted(overlapping_source_ids))
                    raise ToolExecutionException(
                        f"Agent tool {tool_name!r} cannot share its parent session because parent and child "
                        f"ToolApprovalMiddleware instances use the same source_id: {formatted_source_ids}. "
                        "Configure distinct source_id values or set propagate_session=False."
                    )

            parent_state: MutableMapping[str, Any] | None = None
            initial_child_state: dict[str, Any] | None = None
            excluded_state_keys: frozenset[str] = frozenset()
            from ._tools import (
                _FUNCTION_RECOVERY_ENABLED_CONTEXT_KEY,  # pyright: ignore[reportPrivateUsage]
                _FUNCTION_RUN_INPUT_MESSAGES_CONTEXT_KEY,  # pyright: ignore[reportPrivateUsage]
            )

            child_function_invocation_kwargs = dict(ctx.kwargs)
            child_function_invocation_kwargs.pop(_FUNCTION_RUN_INPUT_MESSAGES_CONTEXT_KEY, None)
            child_function_invocation_kwargs.pop(_FUNCTION_RECOVERY_ENABLED_CONTEXT_KEY, None)

            # Propagate application state through a child-owned copy. Framework
            # approval continuation state stays isolated so an unresolved child
            # request can never become pending authority in the parent session.
            if propagate_session and parent_session is not None:
                from ._tools import (
                    _FUNCTION_INVOCATION_BUDGET_STATE_KEY,  # pyright: ignore[reportPrivateUsage]
                    _FUNCTION_RESULT_PAYLOAD_BUDGET_STATE_KEY,  # pyright: ignore[reportPrivateUsage]
                    _PENDING_FUNCTION_SETTLEMENT_STATE_KEY,  # pyright: ignore[reportPrivateUsage]
                    _TOOL_APPROVAL_STATE_KEY,  # pyright: ignore[reportPrivateUsage]
                )

                excluded_state_keys = frozenset({
                    _TOOL_APPROVAL_STATE_KEY,
                    _FUNCTION_INVOCATION_BUDGET_STATE_KEY,
                    _FUNCTION_RESULT_PAYLOAD_BUDGET_STATE_KEY,
                    _PENDING_FUNCTION_SETTLEMENT_STATE_KEY,
                    # Service handles belong to one agent's remote resources, not shared application state.
                    # Exclude them in both directions so later children cannot inherit an earlier child's handles.
                    *_provider_service_session_state_keys(self),
                    *parent_service_session_state_keys,
                    *child_approval_source_ids,
                    *parent_approval_source_ids,
                })
                parent_state = parent_session.state
                child_state = {key: value for key, value in parent_state.items() if key not in excluded_state_keys}
                initial_child_state = dict(child_state)
                session = AgentSession(session_id=parent_session.session_id)
                session.state = child_state

            try:
                stream = self.run(
                    str(kwargs.get(arg_name, "")),
                    stream=True,
                    session=session,
                    function_invocation_kwargs=child_function_invocation_kwargs,
                )
                if stream_callback is not None:
                    # The callback is a host-facing observer: feed it the *released*
                    # updates by consuming the stream, never by registering a transform
                    # hook on it. Hooks can end up applied to buffered content ahead of an
                    # egress gate's verdict, so a
                    # hook-registered observer could see denied or unredacted content.
                    async for update in stream:
                        callback_result = stream_callback(update)
                        if isawaitable(callback_result):
                            await callback_result
                final_response = await stream.get_final_response()
                approval_requests = [
                    request
                    for request in final_response.user_input_requests
                    if request.type == "function_approval_request"
                ]
                other_input_requests = [
                    request
                    for request in final_response.user_input_requests
                    if request.type != "function_approval_request"
                ]
                if approval_requests:
                    requested_tools = sorted(
                        {
                            request.function_call.name or "<unknown>"
                            for request in approval_requests
                            if request.function_call is not None
                        }
                        or {"<unknown>"}
                    )
                    approval_error = (
                        f"Agent tool {tool_name!r} cannot continue because its sub-agent requested approval for "
                        f"{', '.join(requested_tools)}. Configure ToolApprovalMiddleware with auto_approval_rules on "
                        "the sub-agent for immediate policy decisions. Use a workflow for interactive, delayed, or "
                        "durable approval."
                    )
                    if other_input_requests:
                        raise UserInputRequiredException(contents=other_input_requests, message=approval_error)
                    raise ToolExecutionException(approval_error)
                if other_input_requests:
                    raise UserInputRequiredException(contents=other_input_requests)
                # TODO(Copilot): update once #4331 merges
                return final_response.text
            finally:
                if parent_state is not None and initial_child_state is not None:
                    _merge_delegated_session_state(
                        parent_state,
                        initial_child_state,
                        session.state,
                        excluded_keys=excluded_state_keys,
                    )

        from ._tools import FunctionTool

        return FunctionTool(
            name=tool_name,
            description=tool_description,
            func=_agent_wrapper,
            input_model=input_schema,
            approval_mode=approval_mode,
            # Private link for hosts that must know which agent a tool delegates to. Serialization skips it.
            _wrapped_agent=self,
        )


# region Agent


class RawAgent(ContextProvidersMixin, BaseAgent, Generic[OptionsCoT]):
    """A Chat Client Agent without middleware or telemetry layers.

    This is the core chat agent implementation. For most use cases,
    prefer :class:`Agent` which includes all standard layers.

    This is the primary agent implementation that uses a chat client to interact
    with language models. It supports tools, context providers, middleware, and
    both streaming and non-streaming responses.

    The generic type parameter TOptions specifies which options TypedDict this agent
    accepts. This enables IDE autocomplete and type checking for provider-specific options.

    Examples:
        Basic usage:

        .. code-block:: python

            from agent_framework import Agent
            from agent_framework.openai import OpenAIChatClient

            # Create a basic chat agent
            client = OpenAIChatClient(model="gpt-4")
            agent = Agent(client=client, name="assistant", description="A helpful assistant")

            # Run the agent with a simple message
            response = await agent.run("Hello, how are you?")
            print(response.text)

        With tools and streaming:

        .. code-block:: python

            # Create an agent with tools and instructions
            def get_weather(location: str) -> str:
                return f"The weather in {location} is sunny."


            agent = Agent(
                client=client,
                name="weather-agent",
                instructions="You are a weather assistant.",
                tools=get_weather,
                default_options={"temperature": 0.7, "max_tokens": 500},
            )

            # Use streaming responses
            stream = agent.run("What's the weather in Paris?", stream=True)
            async for update in stream:
                print(update.text, end="")
            final = await stream.get_final_response()

        With typed options for IDE autocomplete:

        .. code-block:: python

            from agent_framework import Agent
            from agent_framework.openai import OpenAIChatClient, OpenAIChatOptions

            client = OpenAIChatClient(model="gpt-4o")
            agent: Agent[OpenAIChatOptions] = Agent(
                client=client,
                name="typed-agent",
                instructions="You are a helpful assistant.",
                default_options={
                    "temperature": 0.7,
                    "max_tokens": 500,
                    "include": ["message.output_text.logprobs"],  # OpenAI-specific option
                },
            )

            # Or override default options at runtime
            response = await agent.run(
                "What is 25 * 47?",
                options={"temperature": 0.0},
            )

        Explicit resource management (equivalent to ``async with agent``):

        .. code-block:: python

            await agent.open()
            try:
                response = await agent.run("Hello")
            finally:
                await agent.close()
    """

    AGENT_PROVIDER_NAME: ClassVar[str] = "microsoft.agent_framework"

    def __init__(
        self,
        client: SupportsChatGetResponse[OptionsCoT],
        instructions: str | None = None,
        *,
        id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        default_options: OptionsCoT | None = None,
        context_providers: Sequence[ContextProvider] | None = None,
        middleware: Sequence[MiddlewareTypes] | None = None,
        require_per_service_call_history_persistence: bool = False,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
    ) -> None:
        """Initialize an Agent instance.

        Args:
            client: The chat client to use for the agent.
            instructions: Optional instructions for the agent.
                These will be put into the messages sent to the chat client service as a system message.

        Keyword Args:
            id: The unique identifier for the agent. Will be created automatically if not provided.
            name: The name of the agent.
            description: A brief description of the agent's purpose.
            context_providers: Context providers to include during agent invocation.
            middleware: List of middleware to intercept agent and function invocations. The constructor
                copies the sequence; assign to or mutate the ``middleware`` attribute for post-construction
                changes.
            require_per_service_call_history_persistence: When True (and a HistoryProvider is
                present), the provider always persists history via per-service-call middleware,
                regardless of whether the client stores history server-side. If the client does
                not store history, the middleware also loads providers around each model call and
                drives the function loop with a local conversation; if it does, loading is skipped
                (the service-managed conversation is the source of truth) and the middleware only
                persists. A warning is logged for providers with ``load_messages=True`` when
                loading is skipped because service-side storage is active. When no HistoryProvider
                is present, this flag has no effect (no middleware is installed and nothing is
                persisted).
            default_options: A TypedDict containing chat options. When using a typed agent like
                ``Agent[OpenAIChatOptions]``, this enables IDE autocomplete for
                provider-specific options including temperature, max_tokens, model,
                tool_choice, and provider-specific options like reasoning_effort.
                You can also create your own TypedDict for custom chat clients.
                Note: response_format typing does not flow into run outputs when set via default_options.
                These can be overridden at runtime via the ``options`` parameter of ``run()``.
            tools: The tools to use for the request.
            compaction_strategy: Optional agent-level in-run compaction.
                If both this and a compaction_strategy on the underlying client are set, this one is used.
            tokenizer: Optional agent-level tokenizer.
                If both this and a tokenizer on the underlying client are set, this one is used.
            additional_properties: Additional properties stored on the agent.
        """
        opts = dict(default_options) if default_options else {}

        from ._mcp import MCPTool
        from ._tools import FunctionInvocationLayer

        if not isinstance(client, FunctionInvocationLayer) and isinstance(client, BaseChatClient):
            logger.warning(
                "The provided chat client does not support function invoking, this might limit agent capabilities."
            )

        super().__init__(
            id=id,
            name=name,
            description=description,
            context_providers=context_providers,
            additional_properties=additional_properties,
        )
        self.middleware: list[MiddlewareTypes] | None = (
            _copy_middleware_sequence(middleware) if middleware is not None else None
        )
        self.client = client
        self.compaction_strategy = compaction_strategy
        self.require_per_service_call_history_persistence = require_per_service_call_history_persistence
        self.tokenizer = tokenizer

        # Get tools from options or named parameter (named param takes precedence)
        tools_ = tools if tools is not None else opts.pop("tools", None)

        # Handle instructions - named parameter takes precedence over options
        instructions_ = instructions if instructions is not None else opts.pop("instructions", None)

        # We ignore the MCP Servers here and store them separately,
        # we add their functions to the tools list at runtime
        normalized_tools = _normalize_tools(tools_)
        self.mcp_tools: list[MCPTool] = [tool for tool in normalized_tools if isinstance(tool, MCPTool)]
        agent_tools = [tool for tool in normalized_tools if not isinstance(tool, MCPTool)]

        model = opts.pop("model", None) or getattr(self.client, "model", None)

        # Build chat options dict
        self.default_options: dict[str, Any] = {
            "allow_multiple_tool_calls": opts.pop("allow_multiple_tool_calls", None),
            "conversation_id": opts.pop("conversation_id", None),
            "frequency_penalty": opts.pop("frequency_penalty", None),
            "instructions": instructions_,
            "logit_bias": opts.pop("logit_bias", None),
            "max_tokens": opts.pop("max_tokens", None),
            "metadata": opts.pop("metadata", None),
            "presence_penalty": opts.pop("presence_penalty", None),
            "response_format": opts.pop("response_format", None),
            "seed": opts.pop("seed", None),
            "stop": opts.pop("stop", None),
            "store": opts.pop("store", None),
            "temperature": opts.pop("temperature", None),
            "tool_choice": opts.pop("tool_choice", "auto"),
            "tools": agent_tools,
            "top_p": opts.pop("top_p", None),
            "user": opts.pop("user", None),
            **opts,  # Remaining options are provider-specific
        }
        if model is not None:
            self.default_options["model"] = model
        # Remove None values from chat_options
        self.default_options = {k: v for k, v in self.default_options.items() if v is not None}
        self._async_exit_stack = AsyncExitStack()
        self._update_agent_name_and_description()

    async def open(self) -> Self:
        """Open the client's and configured MCP tools' async contexts.

        Call ``await agent.close()`` when finished, or use ``async with agent``
        to open and close automatically. Already-entered contexts are closed if
        a later context fails to open.

        Returns:
            The agent instance.
        """
        try:
            for context_manager in chain([self.client], self.mcp_tools):
                if isinstance(context_manager, AbstractAsyncContextManager):
                    await self._async_exit_stack.enter_async_context(context_manager)
        except BaseException:
            await self.close()
            raise
        return self

    async def __aenter__(self) -> Self:
        """Enter the async context manager by opening managed resources."""
        return await self.open()

    def _get_history_providers(self) -> list[HistoryProvider]:
        return [provider for provider in self.context_providers if isinstance(provider, HistoryProvider)]

    def _service_continuation_option_names(self) -> tuple[str, ...]:
        """Return the client-declared options that activate service continuation."""
        declared = getattr(self.client, "SERVICE_CONTINUATION_OPTION_NAMES", ("conversation_id",))
        if not isinstance(declared, Sequence) or isinstance(declared, (str, bytes, bytearray)):
            return ("conversation_id",)
        names = tuple(name for name in cast(Sequence[Any], declared) if isinstance(name, str))
        return names or ("conversation_id",)

    def _resolve_per_service_call_history_providers(
        self,
        *,
        service_continuation_present: bool,
        service_stores_history: bool,
    ) -> list[HistoryProvider]:
        history_providers = self._get_history_providers()
        if not self.require_per_service_call_history_persistence or not history_providers:
            return []

        # Without service-side storage the middleware persists locally and drives the function
        # loop with a local sentinel, which cannot be reconciled with an existing service-managed
        # conversation. When the service stores history, an existing conversation id is expected.
        if service_continuation_present and not service_stores_history:
            raise AgentInvalidRequestException(
                "require_per_service_call_history_persistence cannot be used "
                "with an existing service-managed conversation."
            )
        return history_providers

    async def close(self) -> None:
        """Close managed client and MCP contexts, including lazily opened MCP tools."""
        await self._async_exit_stack.aclose()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        """Exit the async context manager by closing managed resources."""
        await self.close()

    def _update_agent_name_and_description(self) -> None:
        """Update the agent name in the chat client.

        Checks if the chat client supports agent name updates. The implementation
        should check if there is already an agent name defined, and if not
        set it to this value.
        """
        update_fn = getattr(self.client, "_update_agent_name_and_description", None)
        if callable(update_fn):
            update_fn(self.name, self.description)

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[False] = ...,
        session: AgentSession | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        options: ChatOptions[ResponseModelBoundT],
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[AgentResponse[ResponseModelBoundT]]: ...

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[False] = ...,
        session: AgentSession | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        options: OptionsCoT | ChatOptions[None] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[AgentResponse[Any]]: ...

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[True],
        session: AgentSession | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        options: OptionsCoT | ChatOptions[Any] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]: ...

    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        options: OptionsCoT | ChatOptions[Any] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[AgentResponse[Any]] | ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
        """Run the agent with the given messages and options.

        Note:
            Since you won't always call ``agent.run()`` directly (it gets called
            through workflows), it is advised to set your default values for
            all the chat client parameters in the agent constructor.
            If both parameters are used, the ones passed to the run methods take precedence.

        Args:
            messages: The messages to process.
            stream: Whether to stream the response. Defaults to False.

        Keyword Args:
            session: The session to use for the agent.
                If None, and no settings for the chat client that indicate otherwise,
                the run will be stateless.
            tools: The tools to use for this specific run (merged with default tools).
            options: A TypedDict containing chat options. When using a typed agent like
                ``Agent[OpenAIChatOptions]``, this enables IDE autocomplete for
                provider-specific options including temperature, max_tokens, model,
                tool_choice, and provider-specific options like reasoning_effort.
            compaction_strategy: Optional per-run compaction override passed to
                ``client.get_response()``. When omitted, the agent-level override
                is used, falling back to the client default.
            tokenizer: Optional per-run tokenizer override passed to
                ``client.get_response()``. When omitted, the agent-level override
                is used, falling back to the client default.
            function_invocation_kwargs: Keyword arguments forwarded to tool invocation.
            client_kwargs: Additional client-specific keyword arguments for the chat client.

        Returns:
            When stream=False: An Awaitable[AgentResponse] containing the agent's response.
            When stream=True: A ResponseStream of AgentResponseUpdate items with
                ``get_final_response()`` for the final AgentResponse.
        """

        async def _prepare_run_context() -> _RunContext:
            return await self._prepare_run_context(
                messages=messages,
                session=session,
                tools=tools,
                options=options,
                compaction_strategy=compaction_strategy,
                tokenizer=tokenizer,
                function_invocation_kwargs=function_invocation_kwargs,
                client_kwargs=client_kwargs,
            )

        # Stamp a fresh identity for this run and adopt a pending run-persistence gate
        # claim targeted at this agent (offered by the middleware layer's final
        # handler). The identity marks this run's dynamic extent — including the
        # streaming consumption below — so an active gate defers exactly this run's
        # own persistence, while nested or middleware-initiated runs (which stamp
        # their own identities here) persist inline at their own run boundaries.
        run_identity: object = object()
        _adopt_run_persistence_gate_claim(self, run_identity)

        if not stream:

            async def _run_non_streaming() -> AgentResponse[Any]:
                with _run_identity_scope(run_identity):
                    ctx = await _prepare_run_context()
                    response = await self._call_chat_client(ctx, stream=False)
                    return await self._parse_non_streaming_response(ctx, response)

            return _run_non_streaming()

        async def _run_streaming() -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
            with _run_identity_scope(run_identity):
                ctx = await _prepare_run_context()
                stream_response = self._call_chat_client(ctx, stream=True)
                return self._parse_streaming_response(ctx, stream_response, run_identity=run_identity)

        return cast(
            ResponseStream[AgentResponseUpdate, AgentResponse[Any]],
            cast(Any, ResponseStream).from_awaitable(_run_streaming()),
        )

    @overload
    def _call_chat_client(
        self,
        context: _RunContext,
        *,
        stream: Literal[False],
    ) -> Awaitable[ChatResponse[Any]]: ...

    @overload
    def _call_chat_client(
        self,
        context: _RunContext,
        *,
        stream: Literal[True],
    ) -> ResponseStream[ChatResponseUpdate, ChatResponse[Any]]: ...

    def _call_chat_client(
        self,
        context: _RunContext,
        *,
        stream: bool,
    ) -> Awaitable[ChatResponse[Any]] | ResponseStream[ChatResponseUpdate, ChatResponse[Any]]:
        """Invoke the downstream chat client for a prepared run context."""
        if stream:
            return self.client.get_response(  # type: ignore[call-overload, no-any-return]
                messages=context["session_messages"],
                stream=True,
                options=context["chat_options"],  # type: ignore[reportArgumentType]
                compaction_strategy=context["compaction_strategy"],
                tokenizer=context["tokenizer"],
                function_invocation_kwargs=context["function_invocation_kwargs"],
                client_kwargs=context["client_kwargs"],
            )

        return self.client.get_response(  # type: ignore[call-overload, no-any-return]
            messages=context["session_messages"],
            stream=False,
            options=context["chat_options"],  # type: ignore[reportArgumentType]
            compaction_strategy=context["compaction_strategy"],
            tokenizer=context["tokenizer"],
            function_invocation_kwargs=context["function_invocation_kwargs"],
            client_kwargs=context["client_kwargs"],
        )

    def _update_session_from_chat_response(
        self,
        session: AgentSession | None,
        response: ChatResponse[Any],
    ) -> None:
        """Update session continuation state from a chat response."""
        if (
            session
            and response.conversation_id
            and not is_local_history_conversation_id(response.conversation_id)
            and session.service_session_id != response.conversation_id
        ):
            session.service_session_id = response.conversation_id

    def _refresh_service_continuation_context(
        self,
        context: _RunContext,
        continuation_token: ContinuationToken | None = None,
    ) -> None:
        """Synchronize provider metadata with the continuation used by the completed run."""
        options = dict(context["chat_options"])
        session = context["session"]
        conversation_id = self._get_chat_conversation_id(session)
        continuation_option_names = self._service_continuation_option_names()
        if continuation_token is not None and "continuation_token" in continuation_option_names:
            for option_name in continuation_option_names:
                options.pop(option_name, None)
            options["continuation_token"] = continuation_token
        elif conversation_id is not None:
            for option_name in continuation_option_names:
                if option_name != "conversation_id":
                    options.pop(option_name, None)
            options["conversation_id"] = conversation_id
        session_context = context["session_context"]
        session_context.service_session_id = session.service_session_id if session is not None else None
        _set_service_continuation(
            session_context,
            _normalize_service_continuation(continuation_option_names, options),
        )

    def _update_session_from_chat_response_update(
        self,
        session: AgentSession | None,
        update: AgentResponseUpdate,
    ) -> None:
        """Update session continuation state from a streaming agent update."""
        if session is None:
            return
        raw = update.raw_representation
        conversation_id = getattr(raw, "conversation_id", None) if raw else None
        if (
            isinstance(conversation_id, str)
            and conversation_id
            and not is_local_history_conversation_id(conversation_id)
            and session.service_session_id != conversation_id
        ):
            session.service_session_id = conversation_id

    async def _parse_non_streaming_response(
        self,
        context: _RunContext,
        response: ChatResponse[Any],
    ) -> AgentResponse[Any]:
        """Finalize a non-streaming chat response into an AgentResponse."""
        if not response:
            raise AgentInvalidResponseException("Chat client did not return a response.")

        for message in response.messages:
            if message.author_name is None:
                message.author_name = context["agent_name"]

        session = context["session"]
        self._update_session_from_chat_response(session, response)
        self._refresh_service_continuation_context(context, response.continuation_token)

        agent_response = _build_agent_response_from_chat_response(
            response,
            response_format=context["chat_options"].get("response_format"),
            suppress_response_id=context["suppress_response_id"],
        )
        agent_response.additional_properties[_EVALUATION_TOOLS_METADATA_KEY] = context["evaluation_tools"]
        session_context = context["session_context"]
        session_context._response = agent_response  # type: ignore[assignment]
        await self._run_after_providers(session=session, context=session_context)
        return agent_response

    def _parse_streaming_response(
        self,
        context: _RunContext,
        stream_response: ResponseStream[ChatResponseUpdate, ChatResponse[Any]],
        *,
        run_identity: object,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
        """Finalize a streaming chat response into an agent response stream."""

        async def _post_hook(response: AgentResponse) -> None:
            # Update thread with conversation_id derived from streaming raw updates.
            # Using response_id here can break function-call continuation for APIs
            # where response IDs are not valid conversation handles.
            conversation_id = self._extract_conversation_id_from_streaming_response(response)

            for message in response.messages:
                if message.author_name is None:
                    message.author_name = context["agent_name"]

            session = context["session"]
            if (
                session
                and conversation_id
                and not is_local_history_conversation_id(conversation_id)
                and session.service_session_id != conversation_id
            ):
                session.service_session_id = conversation_id
            self._refresh_service_continuation_context(context, response.continuation_token)

            session_context = context["session_context"]
            if context["suppress_response_id"]:
                response.response_id = None
            response.additional_properties[_EVALUATION_TOOLS_METADATA_KEY] = context["evaluation_tools"]
            session_context._response = response  # type: ignore[assignment]
            # Result hooks run during finalization, outside the per-pull identity
            # scope registered below, so re-stamp this run's identity around its
            # run-end persistence.
            with _run_identity_scope(run_identity):
                await self._run_after_providers(session=session, context=session_context)

        def _propagate_conversation_id(update: AgentResponseUpdate) -> AgentResponseUpdate:
            """Eagerly propagate conversation_id to session as updates arrive."""
            self._update_session_from_chat_response_update(context["session"], update)
            return update

        def _suppress_response_id(update: AgentResponseUpdate) -> AgentResponseUpdate:
            """Hide raw service response ids when local per-service-call persistence owns continuation."""
            update.response_id = None
            return update

        def _finalizer(updates: Sequence[AgentResponseUpdate]) -> AgentResponse[Any]:
            return self._finalize_response_updates(
                updates,
                response_format=context["chat_options"].get("response_format"),
            )

        stream = stream_response.map(
            transform=partial(
                map_chat_to_agent_update,
                agent_name=self.name,
            ),
            finalizer=_finalizer,
        )
        if context["suppress_response_id"]:
            stream = stream.with_transform_hook(_suppress_response_id)

        # Streaming consumption happens in the consumer's context, outside the
        # _run_identity_scope that wrapped this run's setup. Stamp the run identity
        # around every underlying pull so persistence issued mid-consumption (e.g.
        # per-service-call history persists inside the function-invocation loop)
        # carries this run's identity; nested runs re-stamp their own within theirs.
        stream = stream.with_pull_context_manager(partial(_run_identity_scope, run_identity))

        stream = stream.with_transform_hook(_propagate_conversation_id).with_result_hook(_post_hook)

        async def _with_evaluation_metadata() -> AsyncIterable[AgentResponseUpdate]:
            async for update in stream:
                yield update
            response = await stream.get_final_response()
            metadata_update = AgentResponseUpdate(
                continuation_token=response.continuation_token,
                additional_properties={
                    _EVALUATION_TOOLS_METADATA_KEY: deepcopy(
                        response.additional_properties[_EVALUATION_TOOLS_METADATA_KEY]
                    )
                },
            )
            _copy_operation_state(response, metadata_update)
            yield metadata_update

        async def _finalize_with_metadata(updates: Sequence[AgentResponseUpdate]) -> AgentResponse[Any]:
            return await stream.get_final_response()

        async def _close_with_error() -> None:
            # A generator's aclose() only conveys GeneratorExit, not the stream failure.
            await stream.close(wrapped._stream_error)  # pyright: ignore[reportPrivateUsage]

        wrapped = ResponseStream(
            _with_evaluation_metadata(), finalizer=_finalize_with_metadata, cleanup_hooks=[_close_with_error]
        )
        return wrapped

    def _finalize_response_updates(
        self,
        updates: Sequence[AgentResponseUpdate],
        *,
        response_format: Any | None = None,
    ) -> AgentResponse[Any]:
        """Finalize response updates into a single AgentResponse."""
        final_finish_reason = next(
            (update.finish_reason for update in reversed(updates) if update.finish_reason is not None),
            None,
        )
        if final_finish_reason == "content_filter":
            response_format = None
        if isinstance(self.client, BaseChatClient):
            return self.client._finalize_agent_response_updates(  # pyright: ignore[reportPrivateUsage]
                updates, response_format=response_format
            )
        return AgentResponse.from_updates(
            updates,
            output_format_type=response_format,
        )

    @staticmethod
    def _extract_conversation_id_from_streaming_response(
        response: AgentResponse[Any],
    ) -> str | None:
        """Extract conversation_id from streaming raw updates, if present."""
        raw = response.raw_representation
        if raw is None:
            return None

        raw_items: list[Any] = list(cast(Any, raw)) if isinstance(raw, list) else [raw]
        for item in reversed(raw_items):
            if isinstance(item, Mapping):
                mapped_item = cast(Mapping[str, Any], item)
                value = mapped_item.get("conversation_id")
                if isinstance(value, str) and value:
                    return value
                continue

            value = getattr(item, "conversation_id", None)
            if isinstance(value, str) and value:
                return value

        return None

    async def _prepare_run_context(
        self,
        *,
        messages: AgentRunInputs | None,
        session: AgentSession | None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None,
        options: Mapping[str, Any] | None,
        compaction_strategy: CompactionStrategy | None,
        tokenizer: TokenizerProtocol | None,
        function_invocation_kwargs: Mapping[str, Any] | None,
        client_kwargs: Mapping[str, Any] | None,
    ) -> _RunContext:
        opts = dict(options) if options else {}
        existing_additional_args: dict[str, Any] = opts.pop("additional_function_arguments", None) or {}

        # Run-level tools: the named parameter takes precedence over an options entry
        # (_select_run_level_tools is the framework's single statement of that rule,
        # shared with the middleware layer's run-start resolution). The options entry
        # is consumed either way, so a losing options["tools"] can never ride the
        # remaining options into the request and silently override the resolved list.
        tools_ = _select_run_level_tools(tools, opts)
        opts.pop("tools", None)

        input_messages = normalize_messages(messages)

        # Combine agent-level defaults with runtime options up front so the decisions below read
        # `store` from a single place rather than introspecting both dicts. _merge_options applies
        # the same precedence used for the actual client call (runtime wins; unset/None falls back
        # to the agent default).
        effective_options = _merge_options(self.default_options, opts)

        # `store` in runtime or agent options takes precedence over the client's default
        # storage behavior. An explicit `store=False` forces local (in-memory) history
        # injection even when the client stores server-side by default; an explicit
        # `store=True` forces service-side storage. A `store=None`/unset value means the
        # service falls back to its own default.
        explicit_store = effective_options.get("store")
        # Internal behavior hint: will the service own history for this run? Only when the
        # user left `store` unset do we fall back to the client's STORES_BY_DEFAULT.
        service_stores_history = (
            explicit_store if explicit_store is not None else getattr(self.client, "STORES_BY_DEFAULT", False)
        )
        # Resolve conversation_id from the same combined view so an agent-level default is honored
        # when the runtime omits it (a live session id still takes precedence below).
        effective_conversation_id = cast(str | None, effective_options.get("conversation_id"))
        session_conversation_id = self._get_chat_conversation_id(session)
        resolved_conversation_id = (
            session_conversation_id if session_conversation_id is not None else effective_conversation_id
        )
        continuation_option_names = self._service_continuation_option_names()
        continuation_token_present = (
            "continuation_token" in continuation_option_names
            and effective_options.get("continuation_token") is not None
        )
        if continuation_token_present:
            resolved_conversation_id = None
            for option_name in continuation_option_names:
                if option_name != "continuation_token":
                    effective_options.pop(option_name, None)
                    opts.pop(option_name, None)
        elif resolved_conversation_id is not None:
            for option_name in continuation_option_names:
                if option_name != "conversation_id":
                    effective_options.pop(option_name, None)
                    opts.pop(option_name, None)
            effective_options["conversation_id"] = resolved_conversation_id
        service_continuation = _normalize_service_continuation(
            continuation_option_names,
            effective_options,
        )
        opts.pop("conversation_id", None)
        # Auto-inject InMemoryHistoryProvider when session is provided, no context providers
        # registered, and no service-side storage indicators
        if (
            session is not None
            and not any(
                provider.load_messages for provider in self.context_providers if isinstance(provider, HistoryProvider)
            )
            and not service_continuation[0]
            and not service_stores_history
        ):
            self.context_providers.insert(0, InMemoryHistoryProvider())

        active_session = session
        framework_created_session = False
        if active_session is None and self.context_providers:
            active_session = AgentSession()
            framework_created_session = True
        from ._tools import (
            _filter_pending_settlement_replays,  # pyright: ignore[reportPrivateUsage]
            _load_pending_function_settlement,  # pyright: ignore[reportPrivateUsage]
            _repeatable_input_keys,  # pyright: ignore[reportPrivateUsage]
            _ReplacedRunInput,  # pyright: ignore[reportPrivateUsage]
            _restore_pending_function_settlement_messages,  # pyright: ignore[reportPrivateUsage]
        )

        pending_settlement_messages: list[Message] = []
        pending_settlement = _load_pending_function_settlement(active_session)
        if pending_settlement is not None:
            pending_settlement_messages = _restore_pending_function_settlement_messages(pending_settlement)
            pending_settlement["run_inputs_added"] = False
            # Retain the whole request for the next retry, including the part the filter drops.
            pending_settlement["next_request_keys"] = _repeatable_input_keys(input_messages)
            input_messages = _filter_pending_settlement_replays(input_messages, pending_settlement)

        per_service_call_history_providers = self._resolve_per_service_call_history_providers(
            service_continuation_present=service_continuation[0],
            service_stores_history=service_stores_history,
        )

        # When require_per_service_call_history_persistence is set together with a
        # HistoryProvider, the per-service-call middleware (installed below) always persists
        # the provider. ``service_stores_history`` only selects how the middleware behaves:
        # - service does not store: the middleware also loads providers and drives the function
        #   loop with a local sentinel conversation id, or
        # - service stores: the middleware skips loading (the service owns history) and simply
        #   persists each service call while the real conversation id flows through.
        # In the service-managed case loading is skipped, so warn for providers that expect to load.
        history_providers = self._get_history_providers()
        if self.require_per_service_call_history_persistence and history_providers and service_stores_history:
            for provider in history_providers:
                if provider.load_messages:
                    logger.warning(
                        "HistoryProvider '%s' has load_messages=True but the chat client stores history "
                        "server-side; skipping local history load and relying on the service-managed "
                        "conversation. Set store=False to load from the provider, or load_messages=False "
                        "to silence this warning.",
                        provider.source_id,
                    )

        session_context, chat_options = await self._prepare_session_and_messages(
            session=active_session,
            input_messages=input_messages,
            options=opts,
            conversation_id=resolved_conversation_id,
            service_stores_history=bool(service_stores_history),
            service_continuation=service_continuation,
        )
        recovery_input_messages = session_context.input_messages
        if pending_settlement is None and recovery_input_messages is not input_messages:
            recovery_input_messages = _ReplacedRunInput(recovery_input_messages, _repeatable_input_keys(input_messages))
        if pending_settlement_messages:
            loaded_history = session_context.get_messages(
                sources={provider.source_id for provider in self._get_history_providers() if provider.load_messages}
            )
            pending_settlement_messages = filter_new_messages(loaded_history, pending_settlement_messages)
            session_context.input_messages = [*pending_settlement_messages, *session_context.input_messages]
            prepared_history_context = session_context.metadata.get(_PREPARED_PER_SERVICE_CALL_HISTORY_CONTEXT_KEY)
            if isinstance(prepared_history_context, SessionContext):
                prepared_history_context.input_messages = session_context.input_messages.copy()
        if continuation_token_present:
            for option_name in continuation_option_names:
                if option_name != "continuation_token":
                    chat_options.pop(option_name, None)
        elif resolved_conversation_id is not None:
            for option_name in continuation_option_names:
                if option_name != "conversation_id":
                    chat_options.pop(option_name, None)
        default_additional_args = chat_options.pop("additional_function_arguments", None)
        if isinstance(default_additional_args, Mapping):
            existing_additional_args = {
                **dict(cast(Mapping[str, Any], default_additional_args)),
                **existing_additional_args,
            }

        agent_name = self._get_agent_name()
        from ._mcp import MCPTool
        from ._tools import (
            _PARENT_SERVICE_SESSION_STATE_KEYS_CONTEXT_KEY,  # pyright: ignore[reportPrivateUsage]
            _PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY,  # pyright: ignore[reportPrivateUsage]
        )

        base_tools = _normalize_tools(chat_options.pop("tools", None))
        mcp_duplicate_message = "Tool names must be unique. Consider setting `tool_name_prefix` on the MCPTool."

        # Normalize tools
        normalized_tools = _normalize_tools(tools_)

        # Extract additional function arguments
        effective_function_invocation_kwargs = (
            dict(function_invocation_kwargs) if function_invocation_kwargs is not None else {}
        )
        # Approval middleware that runs for this invocation claims its session-state key here. Keep the claim out of
        # the kwargs that MCP header providers and tools can read. As for the other readers of this private channel,
        # only a frozenset is a claim; any other value is no claim.
        claim = effective_function_invocation_kwargs.pop(_PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY, None)
        claimed_approval_source_ids: frozenset[str] = (
            cast("frozenset[str]", claim) if isinstance(claim, frozenset) else frozenset()
        )
        additional_function_arguments = {**effective_function_invocation_kwargs, **existing_additional_args}

        # Resolve final tool list (configured tools + runtime provided tools + local MCP server tools)
        final_tools = list(base_tools)
        for tool in normalized_tools:
            if isinstance(tool, MCPTool):
                await tool._prepare_for_run(additional_function_arguments)  # pyright: ignore[reportPrivateUsage]
                if not tool.is_connected:
                    # The handshake and discovery requests are issued before any tool call, so the run's
                    # kwargs must reach header_provider here or those requests go out unauthenticated.
                    await self._async_exit_stack.enter_async_context(tool)
                    await tool._prepare_for_run(additional_function_arguments)  # pyright: ignore[reportPrivateUsage]
                _append_unique_tools(
                    final_tools,
                    tool.functions,
                    duplicate_error_message=mcp_duplicate_message,
                )
            else:
                _append_unique_tools(final_tools, [tool])

        for mcp_server in self.mcp_tools:
            await mcp_server._prepare_for_run(additional_function_arguments)  # pyright: ignore[reportPrivateUsage]
            if not mcp_server.is_connected:
                await self._async_exit_stack.enter_async_context(mcp_server)
                await mcp_server._prepare_for_run(  # pyright: ignore[reportPrivateUsage]
                    additional_function_arguments
                )
            _append_unique_tools(
                final_tools,
                mcp_server.functions,
                duplicate_error_message=mcp_duplicate_message,
            )

        from ._tools import (
            _FUNCTION_RECOVERY_ENABLED_CONTEXT_KEY,  # pyright: ignore[reportPrivateUsage]
            _FUNCTION_RUN_INPUT_MESSAGES_CONTEXT_KEY,  # pyright: ignore[reportPrivateUsage]
        )

        additional_function_arguments[_FUNCTION_RUN_INPUT_MESSAGES_CONTEXT_KEY] = recovery_input_messages
        additional_function_arguments[_FUNCTION_RECOVERY_ENABLED_CONTEXT_KEY] = not service_stores_history

        # Claims only add isolated keys; they never remove keys declared by this agent's own middleware.
        additional_function_arguments[_PARENT_TOOL_APPROVAL_SOURCE_IDS_CONTEXT_KEY] = (
            _tool_approval_source_ids(self.middleware) | claimed_approval_source_ids
        )
        # Recompute ownership for this invoking agent; caller kwargs must not replace its declarations.
        additional_function_arguments[_PARENT_SERVICE_SESSION_STATE_KEYS_CONTEXT_KEY] = (
            _provider_service_session_state_keys(self)
        )

        model = opts.pop("model", None)

        # Build options dict from run() options merged with provided options
        run_opts: dict[str, Any] = {
            "conversation_id": resolved_conversation_id,
            "allow_multiple_tool_calls": opts.pop("allow_multiple_tool_calls", None),
            "frequency_penalty": opts.pop("frequency_penalty", None),
            "logit_bias": opts.pop("logit_bias", None),
            "max_tokens": opts.pop("max_tokens", None),
            "metadata": opts.pop("metadata", None),
            "presence_penalty": opts.pop("presence_penalty", None),
            "response_format": opts.pop("response_format", None),
            "seed": opts.pop("seed", None),
            "stop": opts.pop("stop", None),
            "store": opts.pop("store", None),
            "temperature": opts.pop("temperature", None),
            "tool_choice": opts.pop("tool_choice", None),
            "tools": final_tools or None,
            "top_p": opts.pop("top_p", None),
            "user": opts.pop("user", None),
            **opts,  # Remaining options are provider-specific
        }
        if model is not None:
            run_opts["model"] = model
        # _merge_options strips unset (None) options, so e.g. an unset `store` is not forwarded
        # and the service decides its own default.
        co = _merge_options(chat_options, run_opts)
        # The loop marker must remain on SessionContext.options for after_run provider
        # scoping, but it is framework-private metadata and must not reach the client.
        co.pop(_LOOP_ITERATION_TOKEN_KEY, None)

        # Build the first model input from the exact prepared history snapshot, when present.
        prepared_history_context = session_context.metadata.get(_PREPARED_PER_SERVICE_CALL_HISTORY_CONTEXT_KEY)
        session_messages: list[Message] = (
            prepared_history_context.get_messages(include_input=True)
            if isinstance(prepared_history_context, SessionContext)
            else session_context.get_messages(include_input=True)
        )

        effective_client_kwargs = dict(client_kwargs) if client_kwargs is not None else {}
        from ._tools import _APPROVAL_SESSION_IS_AUTHORITATIVE_KEY  # pyright: ignore[reportPrivateUsage]

        effective_client_kwargs.pop(_APPROVAL_SESSION_IS_AUTHORITATIVE_KEY, None)
        if active_session is not None:
            effective_client_kwargs["session"] = active_session
            effective_client_kwargs[_APPROVAL_SESSION_IS_AUTHORITATIVE_KEY] = not framework_created_session
        per_service_call_history_middleware: PerServiceCallHistoryPersistingMiddleware | None = None
        if per_service_call_history_providers and active_session is not None:
            per_service_call_history_middleware = PerServiceCallHistoryPersistingMiddleware(
                agent=self,
                session=active_session,
                providers=per_service_call_history_providers,
                run_context=session_context,
                service_stores_history=service_stores_history,
                prepared_context=(
                    prepared_history_context if isinstance(prepared_history_context, SessionContext) else None
                ),
                service_continuation_option_names=continuation_option_names,
            )
        if per_service_call_history_middleware is not None:
            existing_middleware = cast(
                "MiddlewareTypes | Sequence[MiddlewareTypes] | None", effective_client_kwargs.get("middleware")
            )
            effective_client_kwargs["middleware"] = [
                *_as_middleware_list(existing_middleware),
                per_service_call_history_middleware,
            ]

        provider_middleware = session_context.get_middleware()
        if provider_middleware:
            # Providers may only contribute chat/function middleware (enforced by
            # SessionContext.extend_middleware); declare the same contract here so a
            # bundle member outside these categories fails loudly at this seam too.
            middleware_list = categorize_middleware(provider_middleware, supported_categories=("chat", "function"))
            provider_function_chat_middleware = [
                *middleware_list["function"],
                *middleware_list["chat"],
            ]
            if provider_function_chat_middleware:
                existing_middleware = cast(
                    "MiddlewareTypes | Sequence[MiddlewareTypes] | None", effective_client_kwargs.get("middleware")
                )
                effective_client_kwargs["middleware"] = [
                    *_as_middleware_list(existing_middleware),
                    *provider_function_chat_middleware,
                ]

        evaluation_tools: dict[str, dict[str, Any]] = {}
        if isinstance(self.client, BaseChatClient):
            effective_client_kwargs["_evaluation_tool_capture"] = partial(_capture_evaluation_tools, evaluation_tools)
        else:
            _capture_evaluation_tools(evaluation_tools, co.get("tools"))

        return {
            "session": active_session,
            "session_context": session_context,
            "input_messages": input_messages,
            "session_messages": session_messages,
            "agent_name": agent_name,
            "suppress_response_id": bool(per_service_call_history_providers) and not service_stores_history,
            "chat_options": co,
            "evaluation_tools": evaluation_tools,
            "compaction_strategy": compaction_strategy or self.compaction_strategy,
            "tokenizer": tokenizer or self.tokenizer,
            "client_kwargs": effective_client_kwargs,
            "function_invocation_kwargs": additional_function_arguments,
        }

    async def _prepare_session_and_messages(
        self,
        *,
        session: AgentSession | None,
        input_messages: list[Message] | None = None,
        options: dict[str, Any] | None = None,
        conversation_id: str | None = None,
        service_stores_history: bool = False,
        service_continuation: tuple[bool, str | None] = (False, None),
    ) -> tuple[SessionContext, dict[str, Any]]:
        """Prepare the session context and messages for agent execution.

        Runs the before_run pipeline on all context providers and assembles
        the chat options from default options and provider-contributed context.

        Keyword Args:
            session: The conversation session (None for stateless invocation).
            input_messages: Messages to process.
            options: Runtime options dict (already copied, safe to mutate).
            conversation_id: Effective provider conversation identity after session/default/runtime precedence.
            service_stores_history: Whether the service owns history for this run.
            service_continuation: Whether service history is resumed and its normalized identity.

        Returns:
            A tuple containing:
                - The SessionContext with provider context populated
                - The merged chat options dict
        """
        # Create a shallow copy of options and deep copy non-tool values
        if self.default_options:
            chat_options: dict[str, Any] = {}
            for key, value in self.default_options.items():
                if key == "tools":
                    chat_options[key] = list(value) if value else []
                else:
                    chat_options[key] = deepcopy(value)
        else:
            chat_options = {}

        provider_session = session
        if provider_session is None and self.context_providers:
            provider_session = AgentSession()

        context_options = dict(options or {})
        if conversation_id is not None:
            context_options["conversation_id"] = conversation_id
        if not service_continuation[0]:
            service_continuation = _normalize_service_continuation(
                self._service_continuation_option_names(),
                _merge_options(self.default_options, context_options),
            )
        session_context = SessionContext(
            session_id=provider_session.session_id if provider_session else None,
            service_session_id=provider_session.service_session_id if provider_session else None,
            input_messages=input_messages or [],
            options=context_options,
        )
        _set_service_continuation(session_context, service_continuation)

        # Per-service-call persistence owns later reloads and every write. The first local
        # snapshot is prepared here; service-owned history is not loaded from local providers.
        per_service_call_history_required = self.require_per_service_call_history_persistence and bool(
            self._get_history_providers()
        )

        # Run providers in declared order. Service-owned history remains remote; local
        # per-service-call history is loaded here and reused by the first service call.
        for provider in self.context_providers:
            if per_service_call_history_required and service_stores_history and isinstance(provider, HistoryProvider):
                continue
            if isinstance(provider, HistoryProvider) and not provider.load_messages:
                continue
            if provider_session is None:
                raise RuntimeError("Provider session must be available when context providers are configured.")
            await provider.before_run(
                agent=self,
                session=provider_session,
                context=session_context,
                state=provider_session.state.setdefault(provider.source_id, {}),
            )

        if per_service_call_history_required and not service_stores_history:
            if provider_session is None:
                raise RuntimeError("Provider session must be available when local history is prepared.")
            prepared_context = SessionContext(
                session_id=provider_session.session_id,
                service_session_id=provider_session.service_session_id,
                input_messages=session_context.input_messages.copy(),
                context_messages={
                    source_id: messages.copy() for source_id, messages in session_context.context_messages.items()
                },
                instructions=session_context.instructions.copy(),
                tools=session_context.tools.copy(),
                options=session_context.options.copy(),
                metadata=session_context.metadata,
            )
            prepared_context._compacted_message_order = (  # pyright: ignore[reportPrivateUsage]
                session_context._compacted_message_order  # pyright: ignore[reportPrivateUsage]
            )
            session_context.metadata[_PREPARED_PER_SERVICE_CALL_HISTORY_CONTEXT_KEY] = prepared_context

        # Merge provider-contributed tools into chat_options
        if session_context.tools:
            if chat_options.get("tools") is not None:
                chat_options["tools"].extend(session_context.tools)
            else:
                chat_options["tools"] = list(session_context.tools)

        # Merge provider-contributed instructions into chat_options
        if session_context.instructions:
            combined_instructions = "\n".join(session_context.instructions)
            chat_options["instructions"] = _append_instructions(chat_options.get("instructions"), combined_instructions)

        return session_context, chat_options

    @deprecated(
        "Agent.as_mcp_server() is deprecated and will be removed in the next major version. "
        "Use AgentMCPTool from the agent-framework-hosting-mcp package with your own MCP server instead.",
        category=DeprecationWarning,
    )
    def as_mcp_server(
        self,
        *,
        server_name: str = "Agent",
        version: str | None = None,
        instructions: str | None = None,
        lifespan: Callable[[Server[Any]], AbstractAsyncContextManager[Any]] | None = None,
        **kwargs: Any,
    ) -> Server[Any]:
        """Create an MCP server from an agent instance.

        This function automatically creates a MCP server from an agent instance, it uses the provided arguments to
        configure the server and exposes the agent as a single MCP tool.

        .. deprecated::
            ``as_mcp_server()`` is deprecated and will be removed in the next major version. Use ``AgentMCPTool``
            from the ``agent-framework-hosting-mcp`` package with an application-owned MCP server instead.

        Keyword Args:
            server_name: The name of the server.
            version: The version of the server.
            instructions: The instructions to use for the server.
            lifespan: The lifespan of the server.
            **kwargs: Any extra arguments to pass to the server creation.

        Returns:
            The MCP server instance.
        """
        try:
            from mcp import types
            from mcp.server import ServerRequestContext
            from mcp.server.lowlevel import Server
            from mcp.shared.exceptions import MCPError
        except ModuleNotFoundError as exc:
            raise ModuleNotFoundError(
                "`mcp` is required to use `Agent.as_mcp_server()`. Please install `mcp`."
            ) from exc
        from ._mcp import LOG_LEVEL_MAPPING

        server_args: dict[str, Any] = {
            "name": server_name,
            "instructions": instructions,
        }

        if version is not None:
            server_args["version"] = version

        if lifespan:
            server_args["lifespan"] = lifespan
        if kwargs:
            server_args.update(kwargs)

        agent_tool = self._as_tool(name=self._get_agent_name())

        async def _log(ctx: ServerRequestContext[dict[str, Any]], level: types.LoggingLevel, data: Any) -> None:
            """Log locally and forward through the session handling this request."""
            logger.log(LOG_LEVEL_MAPPING[level], data)
            try:
                await ctx.session.send_log_message(  # pyright: ignore[reportDeprecated]
                    level=level,
                    data=data,
                )
            except Exception as exc:
                logger.error("Failed to send log message to MCP client: %s", exc)

        async def _list_tools(
            ctx: ServerRequestContext[dict[str, Any]], _params: types.PaginatedRequestParams | None
        ) -> types.ListToolsResult:
            """List all tools in the agent."""
            schema = agent_tool.parameters()

            tool = types.Tool(
                name=agent_tool.name,
                description=agent_tool.description,
                input_schema=schema,
            )

            await _log(ctx, level="debug", data=f"Agent tool: {agent_tool}")
            return types.ListToolsResult(tools=[tool])

        async def _call_tool(
            ctx: ServerRequestContext[dict[str, Any]], params: types.CallToolRequestParams
        ) -> types.CallToolResult:
            """Call a tool in the agent."""
            arguments = params.arguments or {}
            name = params.name
            await _log(ctx, level="debug", data=f"Calling tool with args: {arguments}")

            if name != agent_tool.name:
                raise MCPError(
                    code=types.INTERNAL_ERROR,
                    message=f"Tool {name} not found",
                )

            # Create an instance of the input model with the arguments
            try:
                args_instance: BaseModel | dict[str, Any] = (
                    agent_tool.input_model(**arguments) if agent_tool.input_model is not None else arguments
                )
                result = await agent_tool.invoke(arguments=args_instance)
            except Exception as e:
                raise MCPError(
                    code=types.INTERNAL_ERROR,
                    message=f"Error calling tool {name}: {e}",
                ) from e

            # Convert result to MCP content.
            # Currently only text items are forwarded over MCP; rich content
            # (images, audio) is not yet supported in the MCP server path.
            mcp_content: list[types.ContentBlock] = []
            for c in result:
                if c.type == "text" and c.text:
                    mcp_content.append(types.TextContent(type="text", text=c.text))
                elif c.type in ("data", "uri"):
                    logger.warning(
                        "MCP server does not yet forward rich content (images, audio) "
                        "in tool results. Rich content items will be omitted."
                    )
            return types.CallToolResult(content=mcp_content)

        async def _set_logging_level(
            ctx: ServerRequestContext[dict[str, Any]], params: types.SetLevelRequestParams
        ) -> types.EmptyResult:
            """Set the local threshold and confirm it through the requesting MCP session."""
            logger.setLevel(LOG_LEVEL_MAPPING[params.level])
            await _log(ctx, level=params.level, data=f"Log level set to {params.level}")
            return types.EmptyResult()

        server: Server[Any] = Server(  # pyright: ignore[reportDeprecated]
            **server_args,
            on_list_tools=_list_tools,
            on_call_tool=_call_tool,
            on_set_logging_level=_set_logging_level,
        )
        return server

    def _get_agent_name(self) -> str:
        """Get the agent name for message attribution.

        Returns:
            The agent's name, or 'UnnamedAgent' if no name is set.
        """
        return self.name or "UnnamedAgent"


class Agent(
    AgentMiddlewareLayer,
    AgentTelemetryLayer,
    RawAgent[OptionsCoT],
    Generic[OptionsCoT],
):
    """A Chat Client Agent with middleware, telemetry, and full layer support.

    This is the recommended agent class for most use cases. It includes:
    - Agent middleware support for request/response interception
    - OpenTelemetry-based telemetry for observability

    For a minimal implementation without these features, use :class:`RawAgent`.

    Use ``await agent.open()`` and ``await agent.close()`` for explicit resource
    management, or ``async with agent`` to close managed resources automatically.
    """

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[False] = ...,
        session: AgentSession | None = None,
        middleware: Sequence[MiddlewareTypes] | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        options: ChatOptions[ResponseModelBoundT],
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[AgentResponse[ResponseModelBoundT]]: ...

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[False] = ...,
        session: AgentSession | None = None,
        middleware: Sequence[MiddlewareTypes] | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        options: OptionsCoT | ChatOptions[None] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[AgentResponse[Any]]: ...

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[True],
        session: AgentSession | None = None,
        middleware: Sequence[MiddlewareTypes] | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        options: OptionsCoT | ChatOptions[Any] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]: ...

    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        middleware: Sequence[MiddlewareTypes] | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        options: OptionsCoT | ChatOptions[Any] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[AgentResponse[Any]] | ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
        """Run the agent."""
        mark_feature_used(FeatureIndex.CORE_AGENT)
        super_run = cast(
            "Callable[..., Awaitable[AgentResponse[Any]] | ResponseStream[AgentResponseUpdate, AgentResponse[Any]]]",
            super().run,
        )
        return super_run(
            messages=messages,
            stream=stream,
            session=session,
            middleware=middleware,
            tools=tools,
            options=options,
            compaction_strategy=compaction_strategy,
            tokenizer=tokenizer,
            function_invocation_kwargs=function_invocation_kwargs,
            client_kwargs=client_kwargs,
        )

    def __init__(
        self,
        client: SupportsChatGetResponse[OptionsCoT],
        instructions: str | None = None,
        *,
        id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        default_options: OptionsCoT | None = None,
        context_providers: Sequence[ContextProvider] | None = None,
        middleware: Sequence[MiddlewareTypes] | None = None,
        require_per_service_call_history_persistence: bool = False,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        additional_properties: MutableMapping[str, Any] | None = None,
    ) -> None:
        """Initialize an Agent instance."""
        super().__init__(
            client=client,
            instructions=instructions,
            id=id,
            name=name,
            description=description,
            tools=tools,
            default_options=default_options,
            context_providers=context_providers,
            middleware=middleware,
            require_per_service_call_history_persistence=require_per_service_call_history_persistence,
            compaction_strategy=compaction_strategy,
            tokenizer=tokenizer,
            additional_properties=additional_properties,
        )


def _apply_agent_docstrings() -> None:
    """Align public agent docstrings with the raw implementation."""
    apply_layered_docstring(
        AgentMiddlewareLayer.run,
        RawAgent.run,
        extra_keyword_args={
            "middleware": """
                Optional per-run agent, chat, and function middleware.
                Agent middleware wraps the run itself, while chat and function middleware are forwarded to the
                underlying chat-client stack for this call.
            """,
        },
    )
    apply_layered_docstring(AgentTelemetryLayer.run, AgentMiddlewareLayer.run)
    apply_layered_docstring(
        Agent.run,
        RawAgent.run,
        extra_keyword_args={
            "middleware": """
                Optional per-run agent, chat, and function middleware.
                Agent middleware wraps the run itself, while chat and function middleware are forwarded to the
                underlying chat-client stack for this call.
            """,
        },
    )
    apply_layered_docstring(Agent.__init__, RawAgent.__init__)


_apply_agent_docstrings()
