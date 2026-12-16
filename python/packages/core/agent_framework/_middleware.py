# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import sys
from abc import ABC, abstractmethod
from collections.abc import AsyncIterable, Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Literal,
    Protocol,
    TypeAlias,
    TypedDict,
    cast,
    overload,
    runtime_checkable,
)

from ._clients import SupportsChatGetResponse
from ._feature_stage import ExperimentalFeature, experimental
from ._types import (
    AgentResponse,
    AgentResponseUpdate,
    AgentRunInputs,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Message,
    ResponseStream,
    normalize_messages,
)
from .exceptions import MiddlewareException

logger = logging.getLogger(__name__)

_ACTIVE_FUNCTION_MIDDLEWARE_CONTEXT: contextvars.ContextVar[tuple[Any, asyncio.Task[Any] | None] | None] = (
    contextvars.ContextVar("agent_framework_core_active_function_middleware_context", default=None)
)

if sys.version_info >= (3, 13):
    from typing import TypeVar  # pragma: no cover
else:
    from typing_extensions import TypeVar  # pragma: no cover

if TYPE_CHECKING:
    from pydantic import BaseModel

    from ._agents import SupportsAgentRun
    from ._compaction import CompactionStrategy, TokenizerProtocol
    from ._sessions import AgentSession, _RunPersistenceGate  # pyright: ignore[reportPrivateUsage]
    from ._tools import FunctionTool, ToolTypes
    from ._types import ChatOptions

    ResponseModelBoundT = TypeVar("ResponseModelBoundT", bound=BaseModel)


AgentT = TypeVar("AgentT", bound="SupportsAgentRun")
ContextT = TypeVar("ContextT")
UpdateT = TypeVar("UpdateT")


class _EmptyAsyncIterator(Generic[UpdateT]):
    """Empty async iterator that yields nothing.

    Used when middleware terminates without setting a result,
    and we need to provide an empty stream.
    """

    def __aiter__(self) -> _EmptyAsyncIterator[UpdateT]:
        return self

    async def __anext__(self) -> UpdateT:
        raise StopAsyncIteration


def _empty_async_iterable() -> AsyncIterable[Any]:
    """Create an empty async iterable that yields nothing."""
    return _EmptyAsyncIterator()


class MiddlewareTermination(MiddlewareException):
    """Stop the current middleware pipeline gracefully and return its available result.

    Agent and chat middleware keep a result already set on their context, or use
    ``result`` when no context result exists. Function middleware ends the accepted
    function batch without another model turn and returns its terminal result. A tool
    body that raises this exception ends the loop the same way, with or without
    function middleware. When a service-managed conversation must retain that result,
    the function loop submits it in one extra request with tool calling disabled.

    This is a successful stop, not a cancellation signal. To stop a run from outside,
    let middleware watch an event and raise this exception, or raise
    :class:`MiddlewareFailure` to abort with an error. Cancelling the task instead is
    a stop signal: it can leave the session or the service conversation in a failed
    state, and the loop does not try to repair it.
    """

    result: Any = None  # Optional result to return when terminating

    def __init__(self, message: str = "Middleware terminated execution.", *, result: Any = None) -> None:
        super().__init__(message, log_level=None)
        self.result = result


class MiddlewareFailure(MiddlewareException):
    """Fatal middleware signal that aborts the run instead of being absorbed.

    ordinary exceptions raised by **function** middleware (or by the tool it wraps) are
    converted into tool-error results by the function-invocation loop, which then keeps
    running — appropriate for recoverable tool failures, but fail-open for enforcement
    layers and guardrails. ``MiddlewareFailure`` is the loop's explicit fail-closed
    escape: it is never converted into a tool result, the current batch of concurrent
    tool calls is cancelled, no further tool call starts, and the exception propagates
    to the caller of :meth:`Agent.run` (for streaming runs, it is raised when the
    stream is consumed). Completed calls with an available terminal result keep that
    real result. Function middleware that rejects an output must clear ``context.result``
    before raising this exception so recovery cannot send the rejected output. Calls
    without a result receive a terminal error during recovery or service settlement.
    Cancellation is cooperative: an async sibling stops at its
    next suspension point, while a synchronous tool body already executing in a worker
    thread cannot be interrupted. It may complete a side effect after its result has
    become unavailable to the loop.
    On a service-managed conversation (for example a run with ``store=True``), the loop
    makes one extra request to settle the aborted batch before propagating: it submits
    real results that are available and one error ``function_result`` for each remaining
    dangling call. The
    persisted continuation advances to the settlement response (the new handle for
    response-ID continuations), and the settlement response is otherwise discarded.
    This keeps the stored conversation valid, because a service rejects a conversation
    that ends in calls without results.
    This also covers a failure raised while an approved tool is replayed after an
    approval pause. With a caller-owned session and local history, the pending
    settlement transcript retains completed results and prevents their tools from
    running again on retry.

    Agent and chat middleware do not need a dedicated signal — every exception they
    raise already propagates to the caller — and ``MiddlewareFailure`` behaves the same
    there, so one exception type gives uniform fail-loud semantics across all three
    middleware categories.

    Contrast with :class:`MiddlewareTermination`, which stops the pipeline
    successfully and returns its available result without another model turn.
    ``MiddlewareFailure`` still propagates as a failure, even when completed results
    are retained for history recovery or service settlement.

    Middleware must not catch ``MiddlewareFailure`` (let it propagate through
    ``call_next()``): swallowing it converts a fail-closed abort back into a running —
    and possibly unguarded — loop.

    Chain the underlying error so it reaches the caller intact:

    .. code-block:: python

        from agent_framework import FunctionMiddleware, FunctionInvocationContext, MiddlewareFailure


        class EnforcementMiddleware(FunctionMiddleware):
            async def process(self, context: FunctionInvocationContext, call_next):
                try:
                    verdict = await self.check(context.arguments)
                except Exception as exc:
                    # The enforcement layer itself failed: abort instead of running unguarded.
                    raise MiddlewareFailure("policy check failed") from exc
                if verdict.deny:
                    raise MiddlewareFailure(f"denied: {verdict.reason}")
                await call_next()
    """

    def __init__(self, message: str = "Middleware failed.") -> None:
        super().__init__(message, log_level=None)
        self._completed_function_results: list[tuple[Any, Sequence[Any]]] = []


class MiddlewareType(str, Enum):
    """Enum representing the type of middleware.

    Used internally to identify and categorize middleware types.
    """

    AGENT = "agent"
    FUNCTION = "function"
    CHAT = "chat"


def _select_run_level_tools(tools: Any, options: Mapping[str, Any] | None) -> Any:
    """Select this invocation's run-level tool source.

    The named ``tools`` parameter takes precedence over a ``tools`` entry in the
    options mapping. This is the framework's single statement of that rule — the run-start
    resolution (:meth:`AgentContext._resolve_run_start_tools`, projected into
    ``agent_startup`` by observability middleware) and the run's own setup
    (``Agent._prepare_run_context``) both consume it, so the run-start view can never
    disagree with what the run executes.
    """
    if tools is not None:
        return tools
    if options is not None:
        return options.get("tools")
    return None


def _materialize_tool_container(tools: Any) -> Any:
    """Materialize one-shot iterable tool containers into lists, tools untouched.

    ``normalize_tools`` recursively flattens any iterable tool collection — including
    the ``.tools`` collection of wrapper objects — so generators and other single-pass
    iterables are supported containers at every nesting level; but each observer that
    iterates one consumes it for everyone after it. This walks exactly the container
    shapes that flattening walks (in flattening's own order) and lists them once,
    without converting any tool: middleware must keep seeing the caller's original
    tool objects, so identity-based policy checks still fire. Tool leaves pass through
    untouched, and any container or wrapper whose contents needed no materialization
    keeps its identity. A wrapper whose ``.tools`` collection is one-shot (or holds a
    one-shot) cannot be preserved without mutating the caller's object, so exactly
    that case is expanded into its materialized tools — the same contents flattening
    would have produced from it.
    """
    from pydantic import BaseModel

    from ._mcp import MCPTool
    from ._tools import FunctionTool

    def materialize(value: Any) -> Any:
        # Tool leaves flattening never iterates, in flattening's own order.
        if value is None or isinstance(value, (FunctionTool, dict, MCPTool, str, bytes, bytearray)) or callable(value):
            return cast("Any", value)
        # Wrapper objects exposing an iterable ``.tools`` collection (mapping-like
        # toolboxes, pydantic wrappers): flattening reads and iterates that attribute
        # — before its Mapping/BaseModel exclusions — so its contents must be
        # materialized here too.
        collection = getattr(value, "tools", None)
        if isinstance(collection, Iterable) and not isinstance(collection, (str, bytes, bytearray, Mapping)):
            items = [materialize(item) for item in cast("Iterable[Any]", collection)]
            if isinstance(collection, Collection) and all(
                new is old for new, old in zip(items, cast("Collection[Any]", collection))
            ):
                # The collection is safely re-iterable and its contents needed no
                # materialization: keep the wrapper itself.
                return value
            return items
        if isinstance(value, (Mapping, BaseModel)) or not isinstance(value, Iterable):
            return cast("Any", value)
        items = [materialize(item) for item in cast("Iterable[Any]", value)]
        if isinstance(value, Sequence) and all(new is old for new, old in zip(items, cast("Sequence[Any]", value))):
            return cast("Any", value)
        return items

    return materialize(tools)


class AgentContext:
    """Context object for agent middleware invocations.

    This context is passed through the agent middleware pipeline and contains all information
    about the agent invocation.

    Attributes:
        agent: The agent being invoked.
        messages: The messages being sent to the agent.
        session: The agent session for this invocation, if any.
        tools: Run-level tool overrides for this invocation, if any.
        options: The options for the agent invocation as a dict.
        stream: Whether this is a streaming invocation.
        compaction_strategy: Optional per-run compaction override.
        tokenizer: Optional per-run tokenizer override.
        metadata: Metadata dictionary for sharing data between agent middleware.
        result: Agent execution result. Can be observed after calling ``call_next()``
                to see the actual execution result or can be set to override the execution result.
                For non-streaming: should be AgentResponse.
                For streaming: should be ResponseStream[AgentResponseUpdate, AgentResponse].
        kwargs: Legacy runtime keyword arguments visible to agent middleware.
        client_kwargs: Client-specific keyword arguments for downstream chat clients.
        function_invocation_kwargs: Keyword arguments forwarded to tool invocation.

    Examples:
        .. code-block:: python

            from agent_framework import AgentMiddleware, AgentContext


            class LoggingMiddleware(AgentMiddleware):
                async def process(self, context: AgentContext, call_next):
                    print(f"Agent: {context.agent.name}")
                    print(f"Messages: {len(context.messages)}")
                    print(f"Session: {context.session}")
                    print(f"Streaming: {context.stream}")

                    # Store metadata
                    context.metadata["start_time"] = time.time()

                    # Continue execution
                    await call_next()

                    # Access result after execution
                    print(f"Result: {context.result}")
    """

    def __init__(
        self,
        *,
        agent: SupportsAgentRun,
        messages: list[Message],
        session: AgentSession | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        options: Mapping[str, Any] | None = None,
        stream: bool = False,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        metadata: Mapping[str, Any] | None = None,
        result: AgentResponse | ResponseStream[AgentResponseUpdate, AgentResponse] | None = None,
        kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        stream_transform_hooks: Sequence[
            Callable[[AgentResponseUpdate], AgentResponseUpdate | Awaitable[AgentResponseUpdate]]
        ]
        | None = None,
        stream_result_hooks: Sequence[
            Callable[
                [AgentResponse[Any]],
                AgentResponse[Any] | Awaitable[AgentResponse[Any] | None] | None,
            ]
        ]
        | None = None,
        stream_cleanup_hooks: Sequence[Callable[[], Awaitable[None] | None]] | None = None,
    ) -> None:
        """Initialize the AgentContext.

        Args:
            agent: The agent being invoked.
            messages: The messages being sent to the agent.
            session: The agent session for this invocation, if any.
            tools: Run-level tool overrides for this invocation, if any.
            options: The options for the agent invocation as a dict.
            stream: Whether this is a streaming invocation.
            compaction_strategy: Optional per-run compaction override.
            tokenizer: Optional per-run tokenizer override.
            metadata: Metadata dictionary for sharing data between agent middleware.
            result: Agent execution result.
            kwargs: Legacy runtime keyword arguments visible to agent middleware.
            client_kwargs: Client-specific keyword arguments for downstream chat clients.
            function_invocation_kwargs: Keyword arguments forwarded to tool invocation.
            stream_transform_hooks: Hooks to transform streamed updates.
            stream_result_hooks: Hooks to process the final result after streaming.
            stream_cleanup_hooks: Hooks to run after streaming completes.
        """
        self.agent = agent
        self.messages = messages
        self.session = session
        self.tools = tools
        self.options = options
        self.stream = stream
        self.compaction_strategy = compaction_strategy
        self.tokenizer = tokenizer
        self.metadata: dict[str, Any] = dict(metadata) if metadata is not None else {}
        self.result = result
        self.kwargs: dict[str, Any] = dict(kwargs) if kwargs is not None else {}
        self.client_kwargs: dict[str, Any] = dict(client_kwargs) if client_kwargs is not None else {}
        self.function_invocation_kwargs: dict[str, Any] = (
            dict(function_invocation_kwargs) if function_invocation_kwargs is not None else {}
        )
        self.stream_transform_hooks = list(stream_transform_hooks or [])
        self.stream_result_hooks = list(stream_result_hooks or [])
        self.stream_cleanup_hooks = list(stream_cleanup_hooks or [])
        self.stream_update_gates_before: list[Callable[[AgentResponseUpdate], object]] = []
        self.stream_update_gates_after: list[Callable[[AgentResponseUpdate], object]] = []
        self.stream_result_gates_before: list[Callable[[AgentResponse[Any]], object]] = []
        self.stream_result_gates_after: list[Callable[[AgentResponse[Any]], object]] = []
        self.stream_buffer_updates = False
        self.stream_result_to_updates: Callable[[AgentResponse[Any]], Sequence[AgentResponseUpdate]] | None = None
        self.stream_consumption_context_manager_factories: list[Callable[[], Any]] = []
        self._stream_terminal_result_transforms: list[
            Callable[
                [AgentResponse[Any]],
                AgentResponse[Any] | Awaitable[AgentResponse[Any] | None] | None,
            ]
        ] = []
        self._stream_terminal_result_gates: list[Callable[[AgentResponse[Any]], object]] = []
        self._stream_terminal_result_to_updates: (
            Callable[[AgentResponse[Any]], Sequence[AgentResponseUpdate]] | None
        ) = None
        self._stream_terminal_result_is_authoritative = False
        self._stream_release_hooks: list[Callable[[], Awaitable[None] | None]] = []
        self._stream_release_error_hooks: list[Callable[[BaseException], Awaitable[None] | None]] = []
        # Set by egress-enforcement middleware (agent-hooks): the run-persistence gate
        # covering this pipeline's run. The final handler offers it for adoption by
        # the run it starts (see _sessions._offer_run_persistence_gate_claim), so the
        # gate binds to that run's identity and never to middleware-initiated runs.
        self._run_persistence_gate: _RunPersistenceGate | None = None

    @property
    def stream_update_transforms(
        self,
    ) -> list[Callable[[AgentResponseUpdate], AgentResponseUpdate | Awaitable[AgentResponseUpdate]]]:
        """Transforms applied to agent updates after the middleware chain unwinds."""
        return self.stream_transform_hooks

    @stream_update_transforms.setter
    def stream_update_transforms(
        self,
        transforms: Sequence[Callable[[AgentResponseUpdate], AgentResponseUpdate | Awaitable[AgentResponseUpdate]]],
    ) -> None:
        self.stream_transform_hooks = list(transforms)

    @property
    def stream_result_transforms(
        self,
    ) -> list[
        Callable[
            [AgentResponse[Any]],
            AgentResponse[Any] | Awaitable[AgentResponse[Any] | None] | None,
        ]
    ]:
        """Transforms applied to the finalized agent response after middleware unwinds."""
        return self.stream_result_hooks

    @stream_result_transforms.setter
    def stream_result_transforms(
        self,
        transforms: Sequence[
            Callable[
                [AgentResponse[Any]],
                AgentResponse[Any] | Awaitable[AgentResponse[Any] | None] | None,
            ]
        ],
    ) -> None:
        self.stream_result_hooks = list(transforms)

    def _resolve_run_start_tools(self) -> list[ToolTypes]:
        """Resolve the run-start tool list for this invocation, normalized.

        This is the framework's one statement of the run-start tool policy, kept next
        to the run-option rules it mirrors so they evolve together (middleware such as
        agent-hooks reads it instead of re-deriving the precedence): the agent's
        declared tools (:class:`~agent_framework.Agent` keeps them in
        ``default_options["tools"]``; other agent implementations may expose a
        ``tools`` attribute) followed by this invocation's run-level tools, where the
        named ``tools`` parameter takes precedence over a ``tools`` entry in the
        options mapping — matching the run's own resolution in
        ``Agent._prepare_run_context``. Tools registered later in the run (context
        providers during run preparation, MCP servers expanding at connect time,
        progressive tool exposure) are deliberately not part of the run-start view.

        Normalization errors propagate; callers that must not fail should guard.
        """
        from ._tools import normalize_tools

        declared_options = getattr(self.agent, "default_options", None)
        declared: Any = (
            cast("Mapping[str, Any]", declared_options).get("tools") if isinstance(declared_options, Mapping) else None
        )
        if declared is None:
            declared = getattr(self.agent, "tools", None)
        run_level = _select_run_level_tools(self.tools, self.options)
        return [*normalize_tools(declared), *normalize_tools(run_level)]


class FunctionInvocationContext:
    """Context object for function middleware invocations.

    This context is passed through the function middleware pipeline and contains all information
    about the function invocation.

    Attributes:
        function: The function being invoked.
        arguments: The function arguments. In the automatic function-calling loop,
                schema-compatible provider arguments retain the existing normalized
                mapping contract. If provisional normalization rejects provider
                arguments, middleware instead receives the raw JSON-parsed mapping and
                may repair it before calling ``call_next()``. The innermost handler
                validates changed or previously invalid arguments immediately before
                execution, then stores the normalized mapping back on this attribute.
                Middleware that short-circuits without calling ``call_next()`` skips
                final validation and function execution.
        session: The agent session for this invocation, if any.
        metadata: Metadata dictionary for sharing data between function middleware.
        result: Function execution result. This attribute carries no guaranteed type.
                The pipeline assigns :meth:`FunctionTool.invoke`'s output — a
                ``list[Content]``, or the wrapped function's raw return value when the
                tool is configured with ``result_parser=SKIP_PARSING`` — at the innermost
                link of the chain, so only the innermost middleware observes it directly.
                Every middleware above observes whatever the ones below it left behind,
                and any middleware may overwrite it with a value of any type. On the way
                out, only ``list[Content]`` and ``str`` survive intact: every other value,
                a bare ``Content`` included, is stringified into a single text item, so
                rebuild the list rather than assigning one item back. The exception is a
                bare ``Content`` of type ``function_approval_request``, which the
                invocation layer passes through untouched to drive the approval flow.
        kwargs: Additional runtime keyword arguments forwarded to the function invocation.
        parent_service_session_state_keys: Provider-owned keys in ``session.state`` declared by the invoking
                parent agent and its client. The automatic function-calling loop supplies this value. Custom loops
                that directly invoke an agent tool with session propagation must provide it explicitly, including
                an empty collection when the parent declares no such keys.
        tools: The live, mutable list of tools available to the model for the current
                agent run, or ``None`` when the function is invoked outside of a
                function-calling loop (for example via ``FunctionTool.invoke`` directly).
                Tools can add or remove tools during execution using :meth:`add_tools`
                and :meth:`remove_tools` (progressive tool exposure). Mutations take
                effect on the **next** model iteration, not the in-flight batch.

    Examples:
        .. code-block:: python

            from agent_framework import FunctionMiddleware, FunctionInvocationContext


            class ValidationMiddleware(FunctionMiddleware):
                async def process(self, context: FunctionInvocationContext, call_next):
                    print(f"Function: {context.function.name}")
                    print(f"Arguments: {context.arguments}")

                    # Validate arguments
                    if not self.validate(context.arguments):
                        raise MiddlewareTermination("Validation failed")

                    # Continue execution
                    await call_next()

        Progressive tool exposure from inside a tool:

        .. code-block:: python

            from agent_framework import FunctionInvocationContext, tool


            @tool(approval_mode="never_require")
            def load_math_tools(ctx: FunctionInvocationContext) -> str:
                ctx.add_tools([factorial, fibonacci])
                return "Math tools are now available."
    """

    def __init__(
        self,
        function: FunctionTool,
        arguments: BaseModel | Mapping[str, Any],
        session: AgentSession | None = None,
        metadata: Mapping[str, Any] | None = None,
        result: Any = None,
        kwargs: Mapping[str, Any] | None = None,
        tools: list[ToolTypes] | None = None,
        parent_service_session_state_keys: Collection[str] | None = None,
    ) -> None:
        """Initialize the FunctionInvocationContext.

        Args:
            function: The function being invoked.
            arguments: The function arguments. Automatic invocation supplies a normalized
                mapping when provisional validation succeeds, otherwise the raw JSON-parsed
                mapping so middleware can repair it before final validation.
            session: The agent session for this invocation, if any.
            metadata: Metadata dictionary for sharing data between function middleware.
            result: Function execution result. Observed and overridden values do not
                share a type; see the class docstring before type-checking it.
            kwargs: Additional runtime keyword arguments forwarded to the function invocation.
            tools: The live, mutable list of tools for the current agent run. When provided,
                this is the same list object the model sees on the next iteration, so
                appending or removing tools changes the model's available tools.
            parent_service_session_state_keys: Provider-owned keys declared by the invoking parent agent and client,
                or ``None`` when the invocation path cannot establish that ownership.
        """
        self.function = function
        self.arguments = arguments
        self.session = session
        self.metadata: dict[str, Any] = dict(metadata) if metadata is not None else {}
        self.result = result
        self.kwargs: dict[str, Any] = dict(kwargs) if kwargs is not None else {}
        self.parent_service_session_state_keys: frozenset[str] | None = (
            frozenset(parent_service_session_state_keys) if parent_service_session_state_keys is not None else None
        )
        self.tools = tools

    @experimental(feature_id=ExperimentalFeature.PROGRESSIVE_TOOLS)
    def add_tools(
        self,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]],
    ) -> None:
        """Add one or more tools to the current agent run (progressive tool exposure).

        Callable inputs are converted to :class:`FunctionTool`, and tool collections are
        flattened, using the same normalization as the rest of the framework. Added tools
        become available to the model on the **next** iteration of the function-calling
        loop; they do not affect tool calls already requested in the in-flight batch.

        Adding a tool whose name already exists is a no-op when it is the same object, and
        raises ``ValueError`` when it is a different object with a duplicate name.

        Args:
            tools: A single tool/callable or a sequence of tools/callables to add.

        Raises:
            RuntimeError: If the context has no live tools list (for example when the
                function is invoked outside of a function-calling loop).
            ValueError: If a different tool with a duplicate name is added.
        """
        from ._tools import _append_unique_tools, normalize_tools  # type: ignore[reportPrivateUsage]

        if self.tools is None:
            raise RuntimeError(
                "Cannot add tools: this FunctionInvocationContext is not bound to a live "
                "agent run. add_tools is only available for functions invoked within an "
                "agent's function-calling loop."
            )
        # Validate the whole batch against a throwaway copy first, so a duplicate-name
        # clash partway through the batch raises before the live tool list is mutated
        # (all-or-nothing semantics).
        merged = _append_unique_tools(list(self.tools), normalize_tools(tools))
        self.tools[:] = merged

    @experimental(feature_id=ExperimentalFeature.PROGRESSIVE_TOOLS)
    def remove_tools(
        self,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | str | Sequence[str],
    ) -> None:
        """Remove one or more tools from the current agent run (progressive tool exposure).

        Tools may be specified by name, by tool object, or by the original callable. Names
        that are not currently present are ignored. Removals take effect on the **next**
        iteration of the function-calling loop; tool calls already requested in the
        in-flight batch still execute.

        Args:
            tools: A tool name, tool/callable, or a sequence of any of these to remove.

        Raises:
            RuntimeError: If the context has no live tools list (for example when the
                function is invoked outside of a function-calling loop).
        """
        from ._tools import _get_tool_name, normalize_tools  # type: ignore[reportPrivateUsage]

        if self.tools is None:
            raise RuntimeError(
                "Cannot remove tools: this FunctionInvocationContext is not bound to a live "
                "agent run. remove_tools is only available for functions invoked within an "
                "agent's function-calling loop."
            )

        names_to_remove: set[str] = set()
        raw_items: list[Any]
        if isinstance(tools, str):
            raw_items = [tools]
        elif isinstance(tools, Sequence) and not isinstance(tools, (bytes, bytearray)):
            raw_items = list(cast("Sequence[Any]", tools))
        else:
            raw_items = [tools]
        for item in raw_items:
            if isinstance(item, str):
                names_to_remove.add(item)
                continue
            for normalized in normalize_tools(item):
                if name := _get_tool_name(normalized):
                    names_to_remove.add(name)

        if not names_to_remove:
            return
        self.tools[:] = [tool for tool in self.tools if _get_tool_name(tool) not in names_to_remove]


class ChatContext:
    """Context object for chat middleware invocations.

    This context is passed through the chat middleware pipeline and contains all information
    about the chat request.

    Attributes:
        client: The chat client being invoked.
        messages: The messages being sent to the chat client.
        options: The options for the chat request as a dict.
        stream: Whether this is a streaming invocation.
        session: The active agent session for this chat invocation, if any.
        metadata: Metadata dictionary for sharing data between chat middleware.
        result: Chat execution result. Can be observed after calling ``call_next()``
                to see the actual execution result or can be set to override the execution result.
                For non-streaming: should be ChatResponse.
                For streaming: should be ResponseStream[ChatResponseUpdate, ChatResponse].
        kwargs: Additional keyword arguments passed to the chat client.
        function_invocation_kwargs: Keyword arguments forwarded only to tool invocation layers.
        stream_transform_hooks: Hooks applied to transform each streamed update.
        stream_result_hooks: Hooks applied to the finalized response (after finalizer).
        stream_cleanup_hooks: Hooks executed after stream consumption (before finalizer).

    Middleware that constructs provider-local replacement messages can call
    :meth:`record_message_replacement` before downstream middleware runs. The replacement
    remains call-local, but compaction summaries derived from it can be reconciled back to
    the caller-owned source messages.

    Examples:
        .. code-block:: python

            from collections.abc import Awaitable, Callable

            from agent_framework import ChatContext, ChatMiddleware, ChatResponse


            class ChatInspectionMiddleware(ChatMiddleware):
                async def process(
                    self,
                    context: ChatContext,
                    call_next: Callable[[], Awaitable[None]],
                ) -> None:
                    print(f"Chat client: {context.client.__class__.__name__}")
                    print(f"Messages: {len(context.messages)}")
                    model = context.options.get("model") if context.options else None
                    print(f"Model: {model}")

                    # Store metadata
                    context.metadata["message_count"] = len(context.messages)

                    # Continue execution
                    await call_next()

                    # Inspect the finalized result on non-streaming calls
                    if isinstance(context.result, ChatResponse) and context.result.usage_details:
                        context.metadata["usage_details"] = context.result.usage_details
    """

    def __init__(
        self,
        client: SupportsChatGetResponse,
        messages: Sequence[Message],
        options: Mapping[str, Any] | None,
        stream: bool = False,
        session: AgentSession | None = None,
        metadata: Mapping[str, Any] | None = None,
        result: ChatResponse | ResponseStream[ChatResponseUpdate, ChatResponse] | None = None,
        kwargs: Mapping[str, Any] | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        stream_transform_hooks: Sequence[
            Callable[[ChatResponseUpdate], ChatResponseUpdate | Awaitable[ChatResponseUpdate]]
        ]
        | None = None,
        stream_result_hooks: Sequence[
            Callable[
                [ChatResponse[Any]],
                ChatResponse[Any] | Awaitable[ChatResponse[Any] | None] | None,
            ]
        ]
        | None = None,
        stream_cleanup_hooks: Sequence[Callable[[], Awaitable[None] | None]] | None = None,
    ) -> None:
        """Initialize the ChatContext.

        Args:
            client: The chat client being invoked.
            messages: The messages being sent to the chat client.
            options: The options for the chat request as a dict.
            stream: Whether this is a streaming invocation.
            session: The active agent session for this chat invocation, if any.
            metadata: Metadata dictionary for sharing data between chat middleware.
            result: Chat execution result.
            kwargs: Additional keyword arguments passed to the chat client.
            function_invocation_kwargs: Keyword arguments forwarded only to tool invocation layers.
            stream_transform_hooks: Transform hooks to apply to each streamed update.
            stream_result_hooks: Result hooks to apply to the finalized streaming response.
            stream_cleanup_hooks: Cleanup hooks to run after streaming completes.
        """
        self.client = client
        self.messages = messages
        self.options = options
        self.stream = stream
        self.session = session
        self.metadata: dict[str, Any] = dict(metadata) if metadata is not None else {}
        self.result = result
        self.kwargs: dict[str, Any] = dict(kwargs) if kwargs is not None else {}
        self.function_invocation_kwargs: dict[str, Any] = (
            dict(function_invocation_kwargs) if function_invocation_kwargs is not None else {}
        )
        self.stream_transform_hooks = list(stream_transform_hooks or [])
        self.stream_result_hooks = list(stream_result_hooks or [])
        self.stream_cleanup_hooks = list(stream_cleanup_hooks or [])
        self.stream_update_gates_before: list[Callable[[ChatResponseUpdate], object]] = []
        self.stream_update_gates_after: list[Callable[[ChatResponseUpdate], object]] = []
        self.stream_result_gates_before: list[Callable[[ChatResponse[Any]], object]] = []
        self.stream_result_gates_after: list[Callable[[ChatResponse[Any]], object]] = []
        self.stream_buffer_updates = False
        self.stream_result_to_updates: Callable[[ChatResponse[Any]], Sequence[ChatResponseUpdate]] | None = None
        self.stream_consumption_context_manager_factories: list[Callable[[], Any]] = []
        self._stream_terminal_result_transforms: list[
            Callable[
                [ChatResponse[Any]],
                ChatResponse[Any] | Awaitable[ChatResponse[Any] | None] | None,
            ]
        ] = []
        self._stream_terminal_result_gates: list[Callable[[ChatResponse[Any]], object]] = []
        self._stream_terminal_result_to_updates: Callable[[ChatResponse[Any]], Sequence[ChatResponseUpdate]] | None = (
            None
        )
        self._stream_terminal_result_is_authoritative = False
        self._stream_release_hooks: list[Callable[[], Awaitable[None] | None]] = []
        self._stream_release_error_hooks: list[Callable[[BaseException], Awaitable[None] | None]] = []
        self._message_replacements: list[tuple[Message, tuple[Message, ...]]] = []
        self._fallback_reconciliation_messages: list[Message] | None = None

    @property
    def stream_update_transforms(
        self,
    ) -> list[Callable[[ChatResponseUpdate], ChatResponseUpdate | Awaitable[ChatResponseUpdate]]]:
        """Transforms applied to chat updates after the middleware chain unwinds."""
        return self.stream_transform_hooks

    @stream_update_transforms.setter
    def stream_update_transforms(
        self,
        transforms: Sequence[Callable[[ChatResponseUpdate], ChatResponseUpdate | Awaitable[ChatResponseUpdate]]],
    ) -> None:
        self.stream_transform_hooks = list(transforms)

    @property
    def stream_result_transforms(
        self,
    ) -> list[
        Callable[
            [ChatResponse[Any]],
            ChatResponse[Any] | Awaitable[ChatResponse[Any] | None] | None,
        ]
    ]:
        """Transforms applied to the finalized chat response after middleware unwinds."""
        return self.stream_result_hooks

    @stream_result_transforms.setter
    def stream_result_transforms(
        self,
        transforms: Sequence[
            Callable[
                [ChatResponse[Any]],
                ChatResponse[Any] | Awaitable[ChatResponse[Any] | None] | None,
            ]
        ],
    ) -> None:
        self.stream_result_hooks = list(transforms)

    def record_message_replacement(
        self,
        replacement: Message,
        sources: Message | Sequence[Message],
    ) -> Message:
        """Record replacement provenance for downstream compaction reconciliation.

        This method does not modify :attr:`messages` or persist ``replacement``. It records
        that the replacement carries content derived from caller-owned source messages, so
        a downstream compaction summary can durably exclude and summarize those sources.
        When one source becomes multiple replacement messages, record every replacement;
        reconciliation rejects summaries that cover only part of the split.

        Args:
            replacement: A middleware-created replacement message.
            sources: One or more messages replaced by ``replacement``.

        Returns:
            The replacement message, for convenient use while rebuilding a message list.

        Raises:
            TypeError: If ``replacement`` or any source is not a :class:`Message`.
            ValueError: If no sources are provided or the replacement is also a source.
        """
        if not isinstance(replacement, Message):
            raise TypeError("replacement must be a Message")

        if isinstance(sources, Message):
            source_messages = (sources,)
        elif isinstance(sources, Sequence) and not isinstance(sources, (str, bytes, bytearray)):
            source_messages = tuple(sources)
        else:
            raise TypeError("sources must be a Message or a sequence of Message objects")

        if not source_messages:
            raise ValueError("sources must contain at least one Message")

        unique_sources: list[Message] = []
        seen_source_identities: set[int] = set()
        for source in source_messages:
            if not isinstance(source, Message):
                raise TypeError("sources must contain only Message objects")
            if source is replacement:
                raise ValueError("replacement cannot also be one of its sources")
            source_identity = id(source)
            if source_identity in seen_source_identities:
                continue
            seen_source_identities.add(source_identity)
            unique_sources.append(source)

        self._message_replacements.append((replacement, tuple(unique_sources)))
        return replacement


class AgentMiddleware(ABC):
    """Abstract base class for agent middleware that can intercept agent invocations.

    Agent middleware allows you to intercept and modify agent invocations before and after
    execution. You can inspect messages, modify context, override results, or raise
    ``MiddlewareTermination`` to terminate execution early.

    Note:
        AgentMiddleware is an abstract base class. You must subclass it and implement
        the ``process()`` method to create custom agent middleware.

        Calling ``call_next()`` again repeats the agent run, including any completed
        tool calls. For per-request retries, see :class:`ChatMiddleware`.

    Examples:
        Given a configured chat client named ``client``, log each agent invocation.

        .. code-block:: python

            from agent_framework import Agent, AgentContext, AgentMiddleware


            class LoggingMiddleware(AgentMiddleware):
                async def process(self, context: AgentContext, call_next):
                    print(f"Starting {context.agent.name}")
                    await call_next()


            agent = Agent(client=client, name="assistant", middleware=[LoggingMiddleware()])
    """

    @abstractmethod
    async def process(
        self,
        context: AgentContext,
        call_next: Callable[[], Awaitable[None]],
    ) -> None:
        """Process an agent invocation.

        Args:
            context: Agent invocation context containing agent, messages, and metadata.
                    Use context.stream to determine if this is a streaming call.
                    MiddlewareTypes can set context.result to override execution, or observe
                    the actual execution result after calling call_next().
                    For non-streaming: AgentResponse
                    For streaming: AsyncIterable[AgentResponseUpdate]
            call_next: Function to call the next middleware or final agent execution.
                  Does not return anything - all data flows through the context.

        Note:
            MiddlewareTypes should not return anything. All data manipulation should happen
            within the context object. Set context.result to override execution,
            or observe context.result after calling call_next() for actual results.
        """
        ...


@runtime_checkable
class _ApprovalResponseObserver(Protocol):
    """Private capability for authenticated approval lifecycle notifications."""

    def _on_approval_responses(
        self,
        responses: Sequence[Content],
        *,
        session: AgentSession | None,
    ) -> None:
        """Observe non-executing responses already bound to authoritative state."""


class FunctionMiddleware(ABC):
    """Abstract base class for function middleware that can intercept function invocations.

    Function middleware allows you to intercept and modify function/tool invocations before
    and after execution. On entry, schema-compatible calls retain normalized arguments.
    When provisional normalization rejects provider arguments, middleware receives the raw
    JSON-parsed mapping so it can repair provider-specific deviations before calling
    ``call_next()``. The innermost handler validates changed or previously invalid arguments
    immediately before execution and updates ``context.arguments`` with normalized values.
    You can also cache results, log invocations, or override function execution.

    Argument-repair middleware must run before security or policy middleware so those
    layers inspect the effective invocation. Changing arguments after security middleware
    has processed them fails closed with :class:`MiddlewareFailure`.

    Note:
        FunctionMiddleware is an abstract base class. You must subclass it and implement
        the ``process()`` method to create custom function middleware.

    Note:
        Exception semantics inside the function-invocation loop: an ordinary exception
        raised from function middleware is converted into a tool-error result and the
        loop keeps running; raise :class:`MiddlewareTermination` to stop the loop
        gracefully (optionally substituting a result), or :class:`MiddlewareFailure` to
        abort the run fail-closed and propagate the failure to the caller.

    Examples:
        .. code-block:: python

            from agent_framework import FunctionMiddleware, FunctionInvocationContext, Agent


            class CachingMiddleware(FunctionMiddleware):
                def __init__(self):
                    self.cache = {}

                async def process(self, context: FunctionInvocationContext, call_next):
                    cache_key = f"{context.function.name}:{context.arguments}"

                    # Check cache
                    if cache_key in self.cache:
                        context.result = self.cache[cache_key]
                        raise MiddlewareTermination()

                    # Execute function
                    await call_next()

                    # Cache result
                    if context.result:
                        self.cache[cache_key] = context.result


            # Use with an agent
            agent = Agent(client=client, name="assistant", middleware=[CachingMiddleware()])
    """

    @abstractmethod
    async def process(
        self,
        context: FunctionInvocationContext,
        call_next: Callable[[], Awaitable[None]],
    ) -> None:
        """Process a function invocation.

        Args:
            context: Function invocation context containing function, arguments, and metadata.
                    Before ``call_next()``, automatic invocation exposes normalized
                    arguments for schema-compatible calls and raw JSON-parsed arguments
                    when provisional validation failed. Middleware may inspect or replace
                    either mapping. After ``call_next()`` reaches the function, arguments
                    contain their validated, normalized values. MiddlewareTypes can set
                    context.result to override execution, or observe the actual execution
                    result after calling call_next().
            call_next: Function to call the next middleware or final function execution.
                  Does not return anything - all data flows through the context.

        Note:
            MiddlewareTypes should not return anything. All data manipulation should happen
            within the context object. Set context.result to override execution,
            or observe context.result after calling call_next() for actual results.
            The observed value has no guaranteed type: the innermost middleware sees
            :meth:`FunctionTool.invoke`'s output — ``list[Content]``, or the raw return
            value under ``SKIP_PARSING`` — while an outer one sees whatever the inner
            middleware left. Overriding with anything but ``list[Content]`` or ``str``
            collapses the result into a single stringified text item, except a bare
            ``Content`` of type ``function_approval_request``, which passes through
            untouched to drive the approval flow.
        """
        ...


class ChatMiddleware(ABC):
    """Abstract base class for chat middleware that can intercept chat client requests.

    Chat middleware allows you to intercept and modify chat client requests before and after
    execution. You can modify messages, add system prompts, log requests, or override
    chat responses.

    Note:
        ChatMiddleware is an abstract base class. You must subclass it and implement
        the ``process()`` method to create custom chat middleware.

    Examples:
        .. code-block:: python

            from agent_framework import ChatMiddleware, ChatContext, Agent


            class SystemPromptMiddleware(ChatMiddleware):
                def __init__(self, system_prompt: str):
                    self.system_prompt = system_prompt

                async def process(self, context: ChatContext, call_next):
                    # Add system prompt to messages
                    from agent_framework import Message

                    context.messages.insert(0, Message(role="system", contents=[self.system_prompt]))

                    # Continue execution
                    await call_next()


            # Use with an agent
            agent = Agent(
                client=client,
                name="assistant",
                middleware=[SystemPromptMiddleware("You are a helpful assistant.")],
            )

        With a configured OpenAI chat client named ``client``, retry only a model
        request rejected for a temporary rate limit. The function-calling loop
        keeps earlier tool results. Place this middleware last so a retry
        does not repeat other chat middleware. ``max_retries`` counts additional
        calls after the initial attempt. The provider SDK may also retry requests.

        .. code-block:: python

            import asyncio

            from agent_framework import Agent, ChatContext, ChatMiddleware
            from agent_framework.exceptions import ChatClientException
            from openai import RateLimitError


            class RetryMiddleware(ChatMiddleware):
                def __init__(self, max_retries: int = 2):
                    if max_retries < 0:
                        raise ValueError("max_retries must be non-negative")
                    self.max_retries = max_retries

                async def process(self, context: ChatContext, call_next):
                    if context.stream:
                        # Iteration can fail after part of the response has been delivered.
                        await call_next()
                        return

                    for attempt in range(self.max_retries + 1):
                        try:
                            await call_next()
                            return
                        except ChatClientException as exc:
                            cause = exc.__cause__
                            if not isinstance(cause, RateLimitError) or cause.code != "rate_limit_exceeded":
                                raise
                            if attempt == self.max_retries:
                                raise
                            await asyncio.sleep(2**attempt)


            agent = Agent(client=client, middleware=[RetryMiddleware()])
    """

    @abstractmethod
    async def process(
        self,
        context: ChatContext,
        call_next: Callable[[], Awaitable[None]],
    ) -> None:
        """Process a chat client request.

        Args:
            context: Chat invocation context containing chat client, messages, options, and metadata.
                    Use context.stream to determine if this is a streaming call.
                    MiddlewareTypes can set context.result to override execution, or observe
                    the actual execution result after calling call_next().
                    For non-streaming: ChatResponse
                    For streaming: ResponseStream[ChatResponseUpdate, ChatResponse]
            call_next: Function to call the next middleware or final chat execution.
                  Does not return anything - all data flows through the context.

        Note:
            MiddlewareTypes should not return anything. All data manipulation should happen
            within the context object. Set context.result to override execution,
            or observe context.result after calling call_next() for actual results.
        """
        ...


# Pure function type definitions for convenience
AgentMiddlewareCallable = Callable[[AgentContext, Callable[[], Awaitable[None]]], Awaitable[None]]
AgentMiddlewareTypes: TypeAlias = AgentMiddleware | AgentMiddlewareCallable

FunctionMiddlewareCallable = Callable[[FunctionInvocationContext, Callable[[], Awaitable[None]]], Awaitable[None]]
FunctionMiddlewareTypes: TypeAlias = FunctionMiddleware | FunctionMiddlewareCallable

ChatMiddlewareCallable = Callable[[ChatContext, Callable[[], Awaitable[None]]], Awaitable[None]]
ChatMiddlewareTypes: TypeAlias = ChatMiddleware | ChatMiddlewareCallable

ChatAndFunctionMiddlewareTypes: TypeAlias = (
    FunctionMiddleware | FunctionMiddlewareCallable | ChatMiddleware | ChatMiddlewareCallable
)


@experimental(feature_id=ExperimentalFeature.AGENT_HOOKS)
class MiddlewareBundle:
    """An indivisible group of middleware that forms one coherent feature.

    Some features (for example the agent-hooks enforcement middleware) consist of
    several middleware objects that only uphold their contract when installed
    together. A bundle carries those objects as one opaque unit: pass the bundle
    itself (agent-level ``Agent(middleware=[...])`` or per-run
    ``agent.run(middleware=[...])``), and :func:`categorize_middleware` splits its
    members into their agent/function/chat categories while the bundle guarantees
    the members cannot be installed partially — it is deliberately not a sequence,
    so it cannot be unpacked or sliced. Middleware seams that install only some
    categories (chat-client seams install chat and function middleware only)
    enforce the same guarantee by raising ``MiddlewareException`` when a bundle
    member falls into a category they cannot install, instead of silently dropping
    that member.

    Examples:
        .. code-block:: python

            from agent_framework import Agent

            bundle = create_some_feature_middleware(...)
            agent = Agent(client=client, middleware=[bundle, my_other_middleware])
    """

    def __init__(
        self,
        middleware: Sequence[
            AgentMiddleware
            | AgentMiddlewareCallable
            | FunctionMiddleware
            | FunctionMiddlewareCallable
            | ChatMiddleware
            | ChatMiddlewareCallable
        ],
    ) -> None:
        """Initialize the bundle.

        Args:
            middleware: The middleware objects that belong together. Order is
                preserved when the bundle is expanded into the run's pipelines.
                Every member must be categorizable by the framework's own rules
                (an agent/function/chat middleware instance, or a callable with a
                recognizable middleware signature); nested bundles are rejected.

        Raises:
            MiddlewareException: If a member is a nested bundle or cannot be
                categorized as agent, function, or chat middleware.
        """
        members = tuple(middleware)
        for member in members:
            if isinstance(member, MiddlewareBundle):
                raise MiddlewareException(
                    "MiddlewareBundle members must be middleware objects; nesting a "
                    "MiddlewareBundle inside another bundle is not supported."
                )
            if isinstance(member, (AgentMiddleware, FunctionMiddleware, ChatMiddleware)):
                continue
            if callable(member):
                # Raises MiddlewareException when the callable's category cannot be
                # determined — the same validation categorize_middleware applies.
                _determine_middleware_type(member)
                continue
            raise MiddlewareException(
                f"MiddlewareBundle members must be agent, function, or chat middleware; got {type(member).__name__}."
            )
        self._middleware = members

    def __repr__(self) -> str:
        members = ", ".join(type(middleware).__name__ for middleware in self._middleware)
        return f"{type(self).__name__}({members})"


# Type alias for all middleware types
MiddlewareTypes: TypeAlias = (
    AgentMiddleware
    | AgentMiddlewareCallable
    | FunctionMiddleware
    | FunctionMiddlewareCallable
    | ChatMiddleware
    | ChatMiddlewareCallable
    | MiddlewareBundle
)


def _copy_middleware_sequence(source: object | None) -> list[MiddlewareTypes]:
    """Validate and copy a middleware sequence."""
    if source is None:
        return []
    if isinstance(source, (str, bytes)) or not isinstance(source, Sequence):
        raise TypeError("middleware must be a non-string sequence of middleware.")
    return list(cast("Sequence[MiddlewareTypes]", source))


def agent_middleware(func: AgentMiddlewareCallable) -> AgentMiddlewareCallable:
    """Decorator to mark a function as agent middleware.

    This decorator explicitly identifies a function as agent middleware,
    which processes AgentContext objects.

    Args:
        func: The middleware function to mark as agent middleware.

    Returns:
        The same function with agent middleware marker.

    Examples:
        .. code-block:: python

            from agent_framework import agent_middleware, AgentContext, Agent


            @agent_middleware
            async def logging_middleware(context: AgentContext, call_next):
                print(f"Before: {context.agent.name}")
                await call_next()
                print(f"After: {context.result}")


            # Use with an agent
            agent = Agent(client=client, name="assistant", middleware=[logging_middleware])
    """
    # Add marker attribute to identify this as agent middleware
    func._middleware_type: MiddlewareType = MiddlewareType.AGENT  # type: ignore
    return func


def function_middleware(func: FunctionMiddlewareCallable) -> FunctionMiddlewareCallable:
    """Decorator to mark a function as function middleware.

    This decorator explicitly identifies a function as function middleware,
    which processes FunctionInvocationContext objects.

    Args:
        func: The middleware function to mark as function middleware.

    Returns:
        The same function with function middleware marker.

    Examples:
        .. code-block:: python

            from agent_framework import function_middleware, FunctionInvocationContext, Agent


            @function_middleware
            async def logging_middleware(context: FunctionInvocationContext, call_next):
                print(f"Calling: {context.function.name}")
                await call_next()
                print(f"Result: {context.result}")


            # Use with an agent
            agent = Agent(client=client, name="assistant", middleware=[logging_middleware])
    """
    # Add marker attribute to identify this as function middleware
    func._middleware_type: MiddlewareType = MiddlewareType.FUNCTION  # type: ignore
    return func


def chat_middleware(func: ChatMiddlewareCallable) -> ChatMiddlewareCallable:
    """Decorator to mark a function as chat middleware.

    This decorator explicitly identifies a function as chat middleware,
    which processes ChatContext objects.

    Args:
        func: The middleware function to mark as chat middleware.

    Returns:
        The same function with chat middleware marker.

    Examples:
        .. code-block:: python

            from agent_framework import chat_middleware, ChatContext, Agent


            @chat_middleware
            async def logging_middleware(context: ChatContext, call_next):
                print(f"Messages: {len(context.messages)}")
                await call_next()
                print(f"Response: {context.result}")


            # Use with an agent
            agent = Agent(client=client, name="assistant", middleware=[logging_middleware])
    """
    # Add marker attribute to identify this as chat middleware
    func._middleware_type: MiddlewareType = MiddlewareType.CHAT  # type: ignore
    return func


class MiddlewareWrapper(Generic[ContextT]):
    """Generic wrapper to convert pure functions into middleware protocol objects.

    This wrapper allows function-based middleware to be used alongside class-based middleware
    by providing a unified interface.

    Type Parameters:
        ContextT: The type of context object this middleware operates on.
    """

    def __init__(self, func: Callable[[ContextT, Callable[[], Awaitable[None]]], Awaitable[None]]) -> None:
        self.func = func

    async def process(self, context: ContextT, call_next: Callable[[], Awaitable[None]]) -> None:
        await self.func(context, call_next)


class BaseMiddlewarePipeline(ABC):
    """Base class for middleware pipeline execution.

    Provides common functionality for building and executing middleware chains.
    """

    def __init__(self) -> None:
        """Initialize the base middleware pipeline."""
        self._middleware: list[Any] = []

    @abstractmethod
    def _register_middleware(self, middleware: Any) -> None:
        """Register a middleware item.

        Must be implemented by subclasses.

        Args:
            middleware: The middleware to register.
        """
        ...

    @property
    def has_middlewares(self) -> bool:
        """Check if there are any middleware registered.

        Returns:
            True if middleware are registered, False otherwise.
        """
        return bool(self._middleware)

    def _register_middleware_with_wrapper(
        self,
        middleware: Any,
        expected_type: type,
    ) -> None:
        """Generic middleware registration with automatic wrapping.

        Wraps callable middleware in a MiddlewareWrapper if needed.

        Args:
            middleware: The middleware instance or callable to register.
            expected_type: The expected middleware base class type.
        """
        if isinstance(middleware, expected_type):
            self._middleware.append(middleware)
        elif callable(middleware):
            self._middleware.append(MiddlewareWrapper(middleware))  # type: ignore[arg-type]
        else:
            # Preserve the long-standing lenient behavior (do not fail the run), but
            # never skip silently: an unrecognized object here means middleware the
            # caller supplied will not execute.
            logger.warning(
                "Ignoring unrecognized middleware of type %s: it is neither a %s nor a callable "
                "and will not be executed.",
                type(middleware).__name__,
                expected_type.__name__,
            )


def _warn_unbuffered_result_gates(stream: ResponseStream[Any, Any]) -> None:
    """Warn when result gates are registered on a stream that releases updates unbuffered.

    A result gate runs at finalization, so on an unbuffered stream the consumer has already
    received every update by the time the gate raises: the gate fails open. Buffering holds
    the updates until the gates pass. The check reads the final stream state, so gates and
    buffering a middleware configured directly on the stream are reflected too.
    """
    if not stream._stream_updates:  # pyright: ignore[reportPrivateUsage]
        return
    if not (stream._result_gates_before or stream._result_gates_after):  # pyright: ignore[reportPrivateUsage]
        return
    logger.warning(
        "Result gates are registered on a streamed run that releases updates unbuffered; "
        "updates reach the consumer before the gates run, so a gate that raises cannot hold "
        "the answer back. Enable buffering (stream_buffer_updates=True or buffer_updates()) "
        "to make the gates blocking."
    )


class AgentMiddlewarePipeline(BaseMiddlewarePipeline):
    """Executes agent middleware in a chain.

    Manages the execution of multiple agent middleware in sequence, allowing each middleware
    to process the agent invocation and pass control to the next middleware in the chain.
    """

    def __init__(self, *middleware: AgentMiddlewareTypes):
        """Initialize the agent middleware pipeline.

        Args:
            middleware: The list of agent middleware to include in the pipeline.
        """
        super().__init__()
        self._source_middleware: tuple[AgentMiddlewareTypes, ...] = tuple(middleware)
        self._middleware: list[AgentMiddleware] = []

        if middleware:
            for mdlware in middleware:
                self._register_middleware(mdlware)

    def matches(self, middleware: Sequence[AgentMiddlewareTypes]) -> bool:
        """Return whether this pipeline was built from the provided middleware sequence."""
        return self._source_middleware == tuple(middleware)

    def _register_middleware(self, middleware: AgentMiddlewareTypes) -> None:
        """Register an agent middleware item.

        Args:
            middleware: The agent middleware to register.
        """
        self._register_middleware_with_wrapper(middleware, AgentMiddleware)

    async def execute(
        self,
        context: AgentContext,
        final_handler: Callable[
            [AgentContext], Awaitable[AgentResponse] | ResponseStream[AgentResponseUpdate, AgentResponse]
        ],
    ) -> AgentResponse | ResponseStream[AgentResponseUpdate, AgentResponse] | None:
        """Execute the agent middleware pipeline for streaming or non-streaming.

        Args:
            context: The agent invocation context.
            final_handler: The final handler that performs the actual agent execution.

        Returns:
            The agent response after processing through all middleware.
        """
        if not self._middleware:
            context.result = final_handler(context)  # type: ignore[assignment]
            if isinstance(context.result, Awaitable):
                context.result = await context.result
            return context.result

        def create_next_handler(index: int) -> Callable[[], Awaitable[None]]:
            if index >= len(self._middleware):

                async def final_wrapper() -> None:
                    result = final_handler(context)
                    if inspect.isawaitable(result):
                        context.result = await cast(Awaitable[AgentResponse], result)
                    else:
                        context.result = result

                return final_wrapper

            async def current_handler() -> None:
                # MiddlewareTermination bubbles up to execute() to skip post-processing
                await self._middleware[index].process(context, create_next_handler(index + 1))

            return current_handler

        first_handler = create_next_handler(0)
        try:
            await first_handler()
        except MiddlewareTermination as termination:
            if context.result is None:
                context.result = cast(
                    AgentResponse | ResponseStream[AgentResponseUpdate, AgentResponse] | None, termination.result
                )

        if context.result and isinstance(context.result, ResponseStream):
            if context.stream_buffer_updates:
                context.result.buffer_updates(result_to_updates=context.stream_result_to_updates)
            for factory in context.stream_consumption_context_manager_factories:
                context.result.with_consumption_context_manager(factory)
            for hook in reversed(context.stream_update_transforms):
                context.result.with_transform_hook(hook)
            for result_hook in reversed(context.stream_result_transforms):
                context.result.with_result_hook(result_hook)
            for gate in reversed(context.stream_update_gates_before):
                context.result.with_update_gate(gate, phase="before_transform")
            for gate in reversed(context.stream_update_gates_after):
                context.result.with_update_gate(gate, phase="after_transform")
            for gate in reversed(context.stream_result_gates_before):
                context.result.with_result_gate(gate, phase="before_transform")
            for gate in reversed(context.stream_result_gates_after):
                context.result.with_result_gate(gate, phase="after_transform")
            for transform in context._stream_terminal_result_transforms:  # pyright: ignore[reportPrivateUsage]
                context.result._with_terminal_result_transform(transform)  # pyright: ignore[reportPrivateUsage]
            for gate in context._stream_terminal_result_gates:  # pyright: ignore[reportPrivateUsage]
                context.result._with_terminal_result_gate(gate)  # pyright: ignore[reportPrivateUsage]
            if context._stream_terminal_result_to_updates is not None:  # pyright: ignore[reportPrivateUsage]
                context.result._with_terminal_result_to_updates(  # pyright: ignore[reportPrivateUsage]
                    context._stream_terminal_result_to_updates  # pyright: ignore[reportPrivateUsage]
                )
            if context._stream_terminal_result_is_authoritative:  # pyright: ignore[reportPrivateUsage]
                context.result._with_authoritative_terminal_result()  # pyright: ignore[reportPrivateUsage]
            for hook in context._stream_release_hooks:  # pyright: ignore[reportPrivateUsage]
                context.result._with_release_hook(hook)  # pyright: ignore[reportPrivateUsage]
            for hook in context._stream_release_error_hooks:  # pyright: ignore[reportPrivateUsage]
                context.result._with_release_error_hook(hook)  # pyright: ignore[reportPrivateUsage]
            for cleanup_hook in context.stream_cleanup_hooks:
                context.result.with_cleanup_hook(cleanup_hook)
            _warn_unbuffered_result_gates(context.result)
        return context.result


class FunctionMiddlewarePipeline(BaseMiddlewarePipeline):
    """Executes function middleware in a chain.

    Manages the execution of multiple function middleware in sequence, allowing each middleware
    to process the function invocation and pass control to the next middleware in the chain.
    """

    def __init__(self, *middleware: FunctionMiddlewareTypes):
        """Initialize the function middleware pipeline.

        Args:
            middleware: The list of function middleware to include in the pipeline.
        """
        super().__init__()
        self._source_middleware: tuple[FunctionMiddlewareTypes, ...] = tuple(middleware)
        self._middleware: list[FunctionMiddleware] = []

        if middleware:
            for mdlware in middleware:
                self._register_middleware(mdlware)

    def matches(self, middleware: Sequence[FunctionMiddlewareTypes]) -> bool:
        """Return whether this pipeline was built from the provided middleware sequence."""
        return self._source_middleware == tuple(middleware)

    def _notify_approval_responses(
        self,
        responses: Sequence[Content],
        *,
        session: AgentSession | None,
    ) -> None:
        """Notify class-based middleware implementing the private observer capability."""
        for middleware in self._middleware:
            if isinstance(middleware, _ApprovalResponseObserver):
                middleware._on_approval_responses(  # pyright: ignore[reportPrivateUsage]
                    responses, session=session
                )

    def _register_middleware(self, middleware: FunctionMiddlewareTypes) -> None:
        """Register a function middleware item.

        Args:
            middleware: The function middleware to register.
        """
        self._register_middleware_with_wrapper(middleware, FunctionMiddleware)

    async def execute(
        self,
        context: FunctionInvocationContext,
        final_handler: Callable[[FunctionInvocationContext], Awaitable[Any]],
    ) -> Any:
        """Execute the function middleware pipeline.

        Args:
            context: The function invocation context.
            final_handler: The final handler that performs the actual function execution.

        Returns:
            The function result after processing through all middleware.
        """
        if not self._middleware:
            return await final_handler(context)

        def create_next_handler(index: int) -> Callable[[], Awaitable[None]]:
            if index >= len(self._middleware):

                async def final_wrapper() -> None:
                    from ._tools import (
                        _SECURITY_ARGUMENT_MATERIALIZATION_CONTEXT,  # pyright: ignore[reportPrivateUsage]
                        _suspend_security_argument_materialization,  # pyright: ignore[reportPrivateUsage]
                    )

                    security_materialization = _SECURITY_ARGUMENT_MATERIALIZATION_CONTEXT.get()
                    if security_materialization is not None:
                        active_context, materialize, origin_task = security_materialization
                        if context is active_context and asyncio.current_task() is origin_task:
                            materialize(context)
                    with _suspend_security_argument_materialization():
                        # Publish the result only once the handler completes. A handler that raises must not leave
                        # its un-awaited coroutine in context.result, where an outer middleware that swallows the
                        # error (or the loop's failure recording) would mistake it for a successful result.
                        result = final_handler(context)
                        if inspect.isawaitable(result):
                            result = await result
                        context.result = result

                return final_wrapper

            async def current_handler() -> None:
                # MiddlewareTermination bubbles up to execute() to skip post-processing
                await self._middleware[index].process(context, create_next_handler(index + 1))

            return current_handler

        first_handler = create_next_handler(0)
        # Don't suppress MiddlewareTermination - let it propagate to signal loop termination
        pipeline_token = _ACTIVE_FUNCTION_MIDDLEWARE_CONTEXT.set((context, asyncio.current_task()))
        try:
            await first_handler()
        finally:
            _ACTIVE_FUNCTION_MIDDLEWARE_CONTEXT.reset(pipeline_token)

        return context.result


class ChatMiddlewarePipeline(BaseMiddlewarePipeline):
    """Executes chat middleware in a chain.

    Manages the execution of multiple chat middleware in sequence, allowing each middleware
    to process the chat request and pass control to the next middleware in the chain.
    """

    def __init__(self, *middleware: ChatMiddlewareTypes):
        """Initialize the chat middleware pipeline.

        Args:
            middleware: The list of chat middleware to include in the pipeline.
        """
        super().__init__()
        self._source_middleware: tuple[ChatMiddlewareTypes, ...] = tuple(middleware)
        self._middleware: list[ChatMiddleware] = []

        if middleware:
            for mdlware in middleware:
                self._register_middleware(mdlware)

    def matches(self, middleware: Sequence[ChatMiddlewareTypes]) -> bool:
        """Return whether this pipeline was built from the provided middleware sequence."""
        return self._source_middleware == tuple(middleware)

    def _register_middleware(self, middleware: ChatMiddlewareTypes) -> None:
        """Register a chat middleware item.

        Args:
            middleware: The chat middleware to register.
        """
        self._register_middleware_with_wrapper(middleware, ChatMiddleware)

    async def execute(
        self,
        context: ChatContext,
        final_handler: Callable[
            [ChatContext], Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]
        ],
    ) -> ChatResponse | ResponseStream[ChatResponseUpdate, ChatResponse] | None:
        """Execute the chat middleware pipeline.

        Args:
            context: The chat invocation context.
            final_handler: The final handler that performs the actual chat execution.

        Returns:
            The chat response after processing through all middleware.
        """
        if not self._middleware:
            result = final_handler(context)
            if inspect.isawaitable(result):
                resolved_result: ChatResponse | ResponseStream[ChatResponseUpdate, ChatResponse] = await cast(
                    Awaitable[ChatResponse], result
                )
            else:
                resolved_result = result
            context.result = resolved_result
            if context.stream and not isinstance(resolved_result, ResponseStream):
                raise ValueError("Streaming agent middleware requires a ResponseStream result.")
            return resolved_result

        def create_next_handler(index: int) -> Callable[[], Awaitable[None]]:
            if index >= len(self._middleware):

                async def final_wrapper() -> None:
                    context.result = final_handler(context)  # type: ignore[assignment]
                    if inspect.isawaitable(context.result):
                        context.result = await context.result

                return final_wrapper

            async def current_handler() -> None:
                # MiddlewareTermination bubbles up to execute() to skip post-processing
                try:
                    await self._middleware[index].process(context, create_next_handler(index + 1))
                finally:
                    if context._fallback_reconciliation_messages is None:  # pyright: ignore[reportPrivateUsage]
                        context._fallback_reconciliation_messages = list(  # pyright: ignore[reportPrivateUsage]
                            context.messages
                        )

            return current_handler

        first_handler = create_next_handler(0)
        try:
            await first_handler()
        except MiddlewareTermination as termination:
            if context.result is None:
                context.result = cast(
                    ChatResponse | ResponseStream[ChatResponseUpdate, ChatResponse] | None, termination.result
                )

        if context.result and isinstance(context.result, ResponseStream):
            if context.stream_buffer_updates:
                context.result.buffer_updates(result_to_updates=context.stream_result_to_updates)
            for factory in context.stream_consumption_context_manager_factories:
                context.result.with_consumption_context_manager(factory)
            for hook in reversed(context.stream_update_transforms):
                context.result.with_transform_hook(hook)
            for result_hook in reversed(context.stream_result_transforms):
                context.result.with_result_hook(result_hook)
            for gate in reversed(context.stream_update_gates_before):
                context.result.with_update_gate(gate, phase="before_transform")
            for gate in reversed(context.stream_update_gates_after):
                context.result.with_update_gate(gate, phase="after_transform")
            for gate in reversed(context.stream_result_gates_before):
                context.result.with_result_gate(gate, phase="before_transform")
            for gate in reversed(context.stream_result_gates_after):
                context.result.with_result_gate(gate, phase="after_transform")
            for transform in context._stream_terminal_result_transforms:  # pyright: ignore[reportPrivateUsage]
                context.result._with_terminal_result_transform(transform)  # pyright: ignore[reportPrivateUsage]
            for gate in context._stream_terminal_result_gates:  # pyright: ignore[reportPrivateUsage]
                context.result._with_terminal_result_gate(gate)  # pyright: ignore[reportPrivateUsage]
            if context._stream_terminal_result_to_updates is not None:  # pyright: ignore[reportPrivateUsage]
                context.result._with_terminal_result_to_updates(  # pyright: ignore[reportPrivateUsage]
                    context._stream_terminal_result_to_updates  # pyright: ignore[reportPrivateUsage]
                )
            if context._stream_terminal_result_is_authoritative:  # pyright: ignore[reportPrivateUsage]
                context.result._with_authoritative_terminal_result()  # pyright: ignore[reportPrivateUsage]
            for hook in context._stream_release_hooks:  # pyright: ignore[reportPrivateUsage]
                context.result._with_release_hook(hook)  # pyright: ignore[reportPrivateUsage]
            for hook in context._stream_release_error_hooks:  # pyright: ignore[reportPrivateUsage]
                context.result._with_release_error_hook(hook)  # pyright: ignore[reportPrivateUsage]
            for cleanup_hook in context.stream_cleanup_hooks:
                context.result.with_cleanup_hook(cleanup_hook)
            _warn_unbuffered_result_gates(context.result)
        return context.result


# Covariant for chat client options
OptionsCoT = TypeVar(
    "OptionsCoT",
    bound=TypedDict,  # type: ignore[valid-type]
    default="ChatOptions[None]",
    covariant=True,
)


class ChatMiddlewareLayer(Generic[OptionsCoT]):
    """Layer for chat clients to apply chat middleware around response generation."""

    def __init__(
        self,
        *,
        middleware: Sequence[ChatMiddlewareTypes] | None = None,
        **kwargs: Any,
    ) -> None:
        self.chat_middleware = list(middleware) if middleware else []
        self._cached_chat_middleware_pipeline: ChatMiddlewarePipeline | None = None
        super().__init__(**kwargs)

    def _get_chat_middleware_pipeline(
        self,
        middleware: Sequence[ChatMiddlewareTypes],
    ) -> ChatMiddlewarePipeline:
        effective_middleware = [*self.chat_middleware, *middleware]
        if self._cached_chat_middleware_pipeline is not None and self._cached_chat_middleware_pipeline.matches(
            effective_middleware
        ):
            return self._cached_chat_middleware_pipeline

        self._cached_chat_middleware_pipeline = ChatMiddlewarePipeline(*effective_middleware)
        return self._cached_chat_middleware_pipeline

    @overload
    def get_response(
        self,
        messages: Sequence[Message],
        *,
        stream: Literal[False] = ...,
        options: ChatOptions[ResponseModelBoundT],
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[ChatResponse[ResponseModelBoundT]]: ...

    @overload
    def get_response(
        self,
        messages: Sequence[Message],
        *,
        stream: Literal[False] = ...,
        options: OptionsCoT | ChatOptions[None] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[ChatResponse[Any]]: ...

    @overload
    def get_response(
        self,
        messages: Sequence[Message],
        *,
        stream: Literal[True],
        options: OptionsCoT | ChatOptions[Any] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> ResponseStream[ChatResponseUpdate, ChatResponse[Any]]: ...

    def get_response(
        self,
        messages: Sequence[Message],
        *,
        stream: bool = False,
        options: OptionsCoT | ChatOptions[Any] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[ChatResponse[Any]] | ResponseStream[ChatResponseUpdate, ChatResponse[Any]]:
        """Execute the chat pipeline if middleware is configured."""
        super_get_response = super().get_response  # type: ignore[misc]
        effective_client_kwargs = dict(client_kwargs) if client_kwargs is not None else {}
        call_middleware = effective_client_kwargs.pop("middleware", [])
        raw_session = effective_client_kwargs.pop("session", None)
        from ._sessions import AgentSession as _AgentSession

        session = raw_session if isinstance(raw_session, _AgentSession) else None
        context_kwargs = dict(effective_client_kwargs)
        if compaction_strategy is not None:
            context_kwargs["compaction_strategy"] = compaction_strategy
        if tokenizer is not None:
            context_kwargs["tokenizer"] = tokenizer
        pipeline = self._get_chat_middleware_pipeline(call_middleware)
        if not pipeline.has_middlewares:
            return super_get_response(  # type: ignore[no-any-return]
                messages=messages,
                stream=stream,
                options=options,
                compaction_strategy=compaction_strategy,
                tokenizer=tokenizer,
                function_invocation_kwargs=function_invocation_kwargs,
                client_kwargs=effective_client_kwargs,
            )

        context = ChatContext(
            client=self,  # type: ignore[arg-type]
            messages=list(messages),
            options=options,
            stream=stream,
            session=session,
            kwargs=context_kwargs,
            function_invocation_kwargs=function_invocation_kwargs,
        )
        source_messages = messages if isinstance(messages, list) else None
        source_message_identities = {id(message) for message in messages}
        middleware_messages = cast("list[Message]", context.messages)
        downstream_messages: list[Message] | None = None

        async def _execute() -> ChatResponse | ResponseStream[ChatResponseUpdate, ChatResponse] | None:
            def _final_handler(
                middleware_context: ChatContext,
            ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
                nonlocal downstream_messages
                downstream_messages = (
                    middleware_context.messages
                    if isinstance(middleware_context.messages, list)
                    else list(middleware_context.messages)
                )
                middleware_context.messages = downstream_messages
                return self._middleware_handler(middleware_context)

            try:
                return await pipeline.execute(
                    context=context,
                    final_handler=_final_handler,
                )
            finally:
                if source_messages is not None:
                    from ._compaction import _reconcile_compaction_summaries  # pyright: ignore[reportPrivateUsage]

                    if downstream_messages is not None:
                        reconciliation_messages = downstream_messages
                    else:
                        fallback_reconciliation_messages = (
                            context._fallback_reconciliation_messages  # pyright: ignore[reportPrivateUsage]
                        )
                        reconciliation_messages = (
                            fallback_reconciliation_messages
                            if fallback_reconciliation_messages is not None
                            else middleware_messages
                        )

                    _reconcile_compaction_summaries(
                        source_messages,
                        reconciliation_messages,
                        source_message_identities,
                        message_replacements=context._message_replacements,  # pyright: ignore[reportPrivateUsage]
                        warn_on_rejection=True,
                    )

        if stream:
            # For streaming, wrap execution in ResponseStream.from_awaitable
            async def _execute_stream() -> ResponseStream[ChatResponseUpdate, ChatResponse]:
                result = await _execute()
                if result is None:
                    # Create empty stream if middleware terminated without setting result
                    return ResponseStream(_empty_async_iterable())
                if isinstance(result, ResponseStream):
                    return result
                # If result is ChatResponse (shouldn't happen for streaming), raise error
                raise ValueError("Expected ResponseStream for streaming, got ChatResponse")

            return cast(
                ResponseStream[ChatResponseUpdate, ChatResponse[Any]],
                cast(Any, ResponseStream).from_awaitable(_execute_stream()),
            )

        # For non-streaming, return the coroutine directly
        return _execute()  # type: ignore[return-value]

    def _middleware_handler(
        self, context: ChatContext
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        """Internal middleware handler to adapt to pipeline."""
        handler_kwargs = dict(context.kwargs)
        compaction_strategy = handler_kwargs.pop("compaction_strategy", None)
        tokenizer = handler_kwargs.pop("tokenizer", None)
        return cast(
            "Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]",
            super().get_response(  # type: ignore[misc]
                messages=context.messages,
                stream=context.stream,
                options=context.options or {},
                compaction_strategy=compaction_strategy,
                tokenizer=tokenizer,
                function_invocation_kwargs=context.function_invocation_kwargs,
                client_kwargs=handler_kwargs,
            ),
        )


class AgentMiddlewareLayer:
    """Layer for agents to apply agent middleware around run execution."""

    def __init__(
        self,
        *args: Any,
        middleware: Sequence[MiddlewareTypes] | None = None,
        **kwargs: Any,
    ) -> None:
        middleware_sequence = _copy_middleware_sequence(middleware) if middleware is not None else None
        middleware_list = categorize_middleware(middleware_sequence)
        self.agent_middleware = middleware_list["agent"]
        self._cached_agent_middleware_pipeline: AgentMiddlewarePipeline | None = None
        # Pass middleware to super so BaseAgent can store it for dynamic rebuild
        super().__init__(*args, middleware=middleware_sequence, **kwargs)  # type: ignore[call-arg]
        # Note: We intentionally don't extend client's middleware lists here.
        # Chat and function middleware is passed to the chat client at runtime via kwargs
        # in AgentMiddlewareLayer.run(), where it's properly combined with run-level middleware.

    def _get_agent_middleware_pipeline(
        self,
        middleware: Sequence[AgentMiddlewareTypes],
    ) -> AgentMiddlewarePipeline:
        if self._cached_agent_middleware_pipeline is not None and self._cached_agent_middleware_pipeline.matches(
            middleware
        ):
            return self._cached_agent_middleware_pipeline

        self._cached_agent_middleware_pipeline = AgentMiddlewarePipeline(*middleware)
        return self._cached_agent_middleware_pipeline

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
        options: ChatOptions[None] | None = None,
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
        options: ChatOptions[Any] | None = None,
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
        options: ChatOptions[Any] | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tokenizer: TokenizerProtocol | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Awaitable[AgentResponse[Any]] | ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
        """MiddlewareTypes-enabled unified run method."""
        base_middleware = getattr(self, "middleware", None)
        base_middleware_list = categorize_middleware(
            _copy_middleware_sequence(base_middleware) if base_middleware is not None else None
        )
        run_middleware_list = categorize_middleware(
            _copy_middleware_sequence(middleware) if middleware is not None else None
        )
        pipeline = self._get_agent_middleware_pipeline([*base_middleware_list["agent"], *run_middleware_list["agent"]])

        # Combine base and run-level function/chat middleware for forwarding to chat client
        combined_function_chat_middleware = (
            base_middleware_list["function"]
            + base_middleware_list["chat"]
            + run_middleware_list["function"]
            + run_middleware_list["chat"]
        )
        effective_client_kwargs = dict(client_kwargs) if client_kwargs is not None else {}
        if combined_function_chat_middleware:
            effective_client_kwargs["middleware"] = combined_function_chat_middleware
        effective_function_invocation_kwargs = (
            dict(function_invocation_kwargs) if function_invocation_kwargs is not None else {}
        )
        # Select the winning run-level tool route first, then materialize only that
        # source: the losing route is never iterated — a losing one-shot options
        # entry stays untouched for its owner and cannot raise or trigger side
        # effects — and it is dropped from the forwarded options (on a copy), so no
        # layer below (telemetry serialization, run setup) ever consumes or records a
        # source the run will not use. Materialization covers the nested collection
        # forms normalize_tools recursively flattens, so every observer of the run —
        # middleware pipeline, telemetry, run setup — shares one re-iterable
        # structure of the caller's original tool objects: observation never consumes
        # the run's tool source, and identity-based policy checks (for example
        # rejecting one specific privileged callable) keep seeing exactly what the
        # caller supplied.
        selected_tools = _select_run_level_tools(tools, options)
        materialized_tools = _materialize_tool_container(selected_tools)
        if tools is not None:
            tools = materialized_tools
            if options is not None and "tools" in options:
                options = cast(
                    "ChatOptions[Any]",
                    {key: item for key, item in options.items() if key != "tools"},
                )
        elif materialized_tools is not selected_tools:
            # The options mapping supplied the winner; swap the materialized value in
            # on a copy (the caller's mapping is never mutated).
            options = cast("ChatOptions[Any]", {**cast("Mapping[str, Any]", options), "tools": materialized_tools})

        # Execute with middleware if available
        if not pipeline.has_middlewares:
            return super().run(  # type: ignore[misc, no-any-return]
                messages,
                stream=stream,
                session=session,
                tools=tools,
                options=options,
                compaction_strategy=compaction_strategy,
                tokenizer=tokenizer,
                function_invocation_kwargs=effective_function_invocation_kwargs,
                client_kwargs=effective_client_kwargs,
            )

        context = AgentContext(
            agent=self,  # type: ignore[arg-type]
            messages=normalize_messages(messages),
            session=session,
            tools=tools,
            options=options,
            stream=stream,
            compaction_strategy=compaction_strategy,
            tokenizer=tokenizer,
            client_kwargs=effective_client_kwargs,
            function_invocation_kwargs=effective_function_invocation_kwargs,
        )

        async def _execute() -> AgentResponse | ResponseStream[AgentResponseUpdate, AgentResponse] | None:
            return await pipeline.execute(
                context=context,
                final_handler=self._middleware_handler,
            )

        if stream:
            # For streaming, wrap execution in ResponseStream.from_awaitable
            async def _execute_stream() -> ResponseStream[AgentResponseUpdate, AgentResponse]:
                result = await _execute()
                if result is None:
                    # Create empty stream if middleware terminated without setting result
                    return ResponseStream(_empty_async_iterable())
                if isinstance(result, ResponseStream):
                    return result
                # If result is AgentResponse (shouldn't happen for streaming), convert to stream
                raise ValueError("Expected ResponseStream for streaming, got AgentResponse")

            return cast(
                ResponseStream[AgentResponseUpdate, AgentResponse[Any]],
                cast(Any, ResponseStream).from_awaitable(_execute_stream()),
            )

        # For non-streaming, return the coroutine directly
        return _execute()  # type: ignore[return-value]

    def _middleware_handler(
        self, context: AgentContext
    ) -> Awaitable[AgentResponse] | ResponseStream[AgentResponseUpdate, AgentResponse]:
        from ._sessions import _offer_run_persistence_gate_claim  # pyright: ignore[reportPrivateUsage]

        # The final handler starts the run this pipeline (and any egress gate on the
        # context) covers. Offer the gate for adoption by that run — always, so a
        # gate-less pipeline also clears any stale ticket at this boundary.
        _offer_run_persistence_gate_claim(context._run_persistence_gate, self)  # pyright: ignore[reportPrivateUsage]
        return super().run(  # type: ignore[misc, no-any-return]
            context.messages,
            stream=context.stream,
            session=context.session,
            tools=context.tools,
            options=context.options,
            compaction_strategy=context.compaction_strategy,
            tokenizer=context.tokenizer,
            function_invocation_kwargs=context.function_invocation_kwargs,
            client_kwargs=context.client_kwargs,
        )


def _determine_middleware_type(middleware: Any) -> MiddlewareType:
    """Determine the middleware type from function annotations or decorators.

    Args:
        middleware: The middleware function to analyze.

    Returns:
        MiddlewareType.AGENT, MiddlewareType.FUNCTION, or MiddlewareType.CHAT indicating the middleware type.

    Raises:
        MiddlewareException: When middleware type cannot be determined or there's a mismatch.
    """
    middleware_name = getattr(middleware, "__name__", type(middleware).__name__)

    # Check for decorator marker
    decorator_type: MiddlewareType | None = getattr(middleware, "_middleware_type", None)

    # Check for parameter type annotation
    param_type: MiddlewareType | None = None
    try:
        sig = inspect.signature(middleware)
        params = list(sig.parameters.values())

        # Must have at least 2 parameters (context and call_next)
        if len(params) >= 2:
            annotation = params[0].annotation
            # Postponed (``from __future__ import annotations``) or quoted annotations are
            # strings; match them by class name without evaluating them.
            annotation_name: str | None
            if isinstance(annotation, str):
                annotation = annotation.strip()
                # A quoted annotation under postponed evaluation keeps its quotes, e.g. "'ChatContext'".
                if len(annotation) >= 2 and annotation[0] == annotation[-1] and annotation[0] in "'\"":
                    annotation = annotation[1:-1].strip()
                annotation_name = annotation.rsplit(".", 1)[-1].strip()
            else:
                annotation_name = getattr(annotation, "__name__", None)
            if annotation_name is not None:
                if annotation_name == "AgentContext":
                    param_type = MiddlewareType.AGENT
                elif annotation_name == "FunctionInvocationContext":
                    param_type = MiddlewareType.FUNCTION
                elif annotation_name == "ChatContext":
                    param_type = MiddlewareType.CHAT
        else:
            # Not enough parameters - can't be valid middleware
            raise MiddlewareException(
                f"Middleware function must have at least 2 parameters (context, call_next), "
                f"but {middleware_name} has {len(params)}"
            )
    except Exception as e:
        if isinstance(e, MiddlewareException):
            raise
        # Signature inspection failed - continue with other checks
        pass

    if decorator_type and param_type:
        # Both decorator and parameter type specified - they must match
        if decorator_type != param_type:
            raise MiddlewareException(
                f"MiddlewareTypes type mismatch: decorator indicates '{decorator_type.value}' "
                f"but parameter type indicates '{param_type.value}' for function {middleware_name}"
            )
        return decorator_type

    if decorator_type:
        # Just decorator specified - rely on decorator
        return decorator_type

    if param_type:
        # Just parameter type specified - rely on types
        return param_type

    # Neither decorator nor parameter type specified - throw exception
    raise MiddlewareException(
        f"Cannot determine middleware type for function {middleware_name}. "
        f"Please either use @agent_middleware/@function_middleware/@chat_middleware decorators "
        f"or specify parameter types (AgentContext, FunctionInvocationContext, or ChatContext)."
    )


class MiddlewareDict(TypedDict):
    agent: list[AgentMiddleware | AgentMiddlewareCallable]
    function: list[FunctionMiddleware | FunctionMiddlewareCallable]
    chat: list[ChatMiddleware | ChatMiddlewareCallable]


def _as_middleware_list(
    source: MiddlewareTypes | Sequence[MiddlewareTypes] | None,
) -> list[MiddlewareTypes]:
    """Normalize one middleware source into a list — the bare-source rule's single owner.

    ``None`` is empty; a sequence (never str/bytes) is taken element-wise; any other
    bare source — a single middleware object or a :class:`MiddlewareBundle`, which is
    deliberately not a sequence — is one element. The ``None`` check is deliberate
    (not truthiness): a bare middleware object with a falsy ``__bool__``/``__len__``
    still counts as one element, never silently dropped.
    """
    if source is None:
        return []
    if isinstance(source, Sequence) and not isinstance(source, (str, bytes)):
        return list(cast("Sequence[MiddlewareTypes]", source))
    return [cast("MiddlewareTypes", source)]


def categorize_middleware(
    *middleware_sources: MiddlewareTypes | Sequence[MiddlewareTypes] | None,
    supported_categories: Collection[str] | None = None,
) -> MiddlewareDict:
    """Categorize middleware from multiple sources into agent, function, and chat types.

    Args:
        *middleware_sources: Variable number of middleware sources to categorize.
            A bare (non-sequence) source — a single middleware object or a
            :class:`MiddlewareBundle` — is treated as a one-element list
            (normalization is owned by :func:`_as_middleware_list`).

    Keyword Args:
        supported_categories: The categories the call site actually installs, e.g.
            ``("chat", "function")`` at chat-client seams. When provided, middleware
            that categorizes outside these is not returned: a bare middleware object
            is skipped with a warning (mirroring pipeline registration's leniency),
            while a :class:`MiddlewareBundle` member raises ``MiddlewareException`` —
            a bundle is indivisible, so dropping one member would silently install a
            partial feature. ``None`` (default) supports every category.

    Returns:
        Dict with keys "agent", "function", "chat" containing lists of categorized middleware.

    Raises:
        MiddlewareException: If a bundle member falls outside ``supported_categories``.
    """
    result: MiddlewareDict = {"agent": [], "function": [], "chat": []}

    # Merge all middleware sources into a single list (bare-source normalization is
    # owned by _as_middleware_list).
    all_middleware: list[Any] = []
    for source in middleware_sources:
        all_middleware.extend(_as_middleware_list(source))

    # Expand bundles first: a bundle's members are categorized individually (in
    # order) but travel as one unit, so a feature spanning several categories can
    # never be partially installed. Membership is remembered so an unsupported
    # category can fail loudly for bundle members below.
    expanded_middleware: list[Any] = []
    bundle_member_ids: set[int] = set()
    for middleware in all_middleware:
        if isinstance(middleware, MiddlewareBundle):
            members = middleware._middleware  # pyright: ignore[reportPrivateUsage]
            bundle_member_ids.update(id(member) for member in members)
            expanded_middleware.extend(members)
        else:
            expanded_middleware.append(middleware)
    all_middleware = expanded_middleware

    # Categorize each middleware item
    for middleware in all_middleware:
        category: Literal["agent", "function", "chat"]
        if isinstance(middleware, AgentMiddleware):
            category = "agent"
        elif isinstance(middleware, FunctionMiddleware):
            category = "function"
        elif isinstance(middleware, ChatMiddleware):
            category = "chat"
        elif callable(middleware):
            # Always call _determine_middleware_type to ensure proper validation
            middleware_type = _determine_middleware_type(middleware)
            if middleware_type == MiddlewareType.AGENT:
                category = "agent"
            elif middleware_type == MiddlewareType.FUNCTION:
                category = "function"
            else:
                category = "chat"
        else:
            # Fallback to agent middleware for unknown types
            category = "agent"
        if supported_categories is not None and category not in supported_categories:
            supported_text = ", ".join(sorted(supported_categories))
            if id(middleware) in bundle_member_ids:
                raise MiddlewareException(
                    f"MiddlewareBundle member {type(middleware).__name__} is {category} middleware, but this "
                    f"middleware seam supports only {supported_text} middleware. A bundle is one indivisible "
                    "feature and cannot be partially installed; pass the bundle to the agent instead "
                    "(Agent(middleware=[...]) or agent.run(middleware=[...]))."
                )
            logger.warning(
                "Ignoring %s middleware of type %s: this middleware seam supports only %s middleware "
                "and it will not be executed.",
                category,
                getattr(middleware, "__name__", type(middleware).__name__),
                supported_text,
            )
            continue
        result[category].append(cast("Any", middleware))

    return result
