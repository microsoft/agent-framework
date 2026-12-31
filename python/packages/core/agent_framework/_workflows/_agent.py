# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterable, Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Literal,
    TypedDict,  # pragma: no cover
    cast,
    overload,
)

from .._agents import BaseAgent
from .._sessions import (
    AgentSession,
    ContextProvider,
    HistoryProvider,
    InMemoryHistoryProvider,
    SessionContext,
)
from .._tools import ToolTypes
from .._types import (
    AgentResponse,
    AgentResponseUpdate,
    AgentRunInputs,
    Content,
    FinishReason,
    FinishReasonLiteral,
    Message,
    ResponseStream,
    UsageDetails,
    _copy_operation_state,  # pyright: ignore[reportPrivateUsage]
    add_usage_details,
    merge_additional_properties,
)
from ..exceptions import AgentException, AgentInvalidRequestException, AgentInvalidResponseException
from ._checkpoint import CheckpointStorage
from ._events import (
    AGENT_FORWARDED_EVENT_TYPES,
    WorkflowEvent,
    WorkflowRunState,
)
from ._message_utils import normalize_messages_input
from ._typing_utils import is_instance_of, is_type_compatible

if TYPE_CHECKING:
    from ._workflow import Workflow, WorkflowInvocationKwargs

logger = logging.getLogger(__name__)


_INTERNAL_CALL_CONTENT_TYPES = frozenset({"function_call", "function_approval_response"})


def _contains_internal_call_content(contents: Sequence[Content] | None) -> bool:
    """True when any content is a function-call envelope (a call or an approval response).

    Informational-only calls are transcript records that intentionally have no tool
    result, so they stay caller-facing instead of being treated as internal envelopes.
    """
    return any(
        getattr(content, "type", None) in _INTERNAL_CALL_CONTENT_TYPES
        and not getattr(content, "informational_only", False)
        for content in contents or ()
    )


def _caller_facing_messages(messages: Iterable[Message]) -> list[Message]:
    """Return the messages a workflow-as-agent caller should see.

    Non-assistant messages are dropped: system prompts and tool results are internal
    workflow artifacts, and user messages would be re-emitted (e.g. from GroupChat
    orchestrators that yield full conversation history). Assistant messages carrying
    function-call envelopes are dropped whole, reasoning included: their tool-role
    results are excluded by the role policy, and a call without its result is an
    invalid transcript for providers that validate call/result pairing on replay.
    """
    return [
        message
        for message in messages
        if message.role == "assistant" and not _contains_internal_call_content(message.contents)
    ]


class _StreamingRoleGate:
    """Track the declared role per streamed message across response updates.

    Non-assistant streams may declare ``role`` only on their first delta and use
    ``role=None`` continuation chunks. A declared role is remembered per message id, so
    continuation chunks of a user stream cannot leak through the assistant-only filter
    while an unrelated role-less message from another stream (or a later message of the
    same run) is not stained by it. Updates without a message id share one fallback
    slot, which stays conservative for streams that never identify their messages.
    """

    def __init__(self) -> None:
        self._declared_roles: dict[str | None, str] = {}

    def should_forward(self, role: str | None, message_id: str | None = None) -> bool:
        if role is not None:
            self._declared_roles[message_id] = role
        effective_role = role if role is not None else self._declared_roles.get(message_id)
        return effective_role is None or effective_role == "assistant"


class WorkflowAgent(BaseAgent):
    """An `Agent` subclass that wraps a workflow and exposes it as an agent.

    A ``WorkflowAgent`` wraps one stateful workflow. The ``session`` passed to :meth:`run` applies to the
    wrapper only. It is not passed to the executors inside the workflow, and an ``AgentExecutor`` keeps its
    own session between runs. One instance must therefore not serve callers that need independent
    state, and while one caller's request is pending, other runs of the same instance fail until it is
    resolved. Create a new workflow and ``WorkflowAgent`` for each caller or conversation. Exposing a
    ``WorkflowAgent`` as a tool with ``as_tool()`` is not supported, because every caller of the tool would share
    this workflow.
    """

    # Class variable for the request info function name
    REQUEST_INFO_FUNCTION_NAME: ClassVar[str] = "request_info"

    @dataclass
    class RequestInfoFunctionArgs:
        request_id: str
        request_event: WorkflowEvent

        def to_dict(self) -> dict[str, Any]:
            return {"request_id": self.request_id, "request_event": self.request_event.to_dict()}

        @classmethod
        def from_dict(
            cls,
            payload: dict[str, Any],
            *,
            allowed_types: Mapping[str, type[Any]] | None = None,
        ) -> WorkflowAgent.RequestInfoFunctionArgs:
            """Create request-info function arguments from a dictionary.

            Args:
                payload: Serialized request-info function arguments.
                allowed_types: Optional exact mapping of serialized names to trusted custom types.
            """
            if "request_id" not in payload or "request_event" not in payload:
                raise ValueError(
                    "Invalid payload for RequestInfoFunctionArgs. 'request_id' and 'request_event' are required."
                )
            if not payload["request_id"]:
                raise ValueError("request_id cannot be empty.")

            return cls(
                request_id=payload.get("request_id", ""),
                request_event=WorkflowEvent.from_dict(
                    payload.get("request_event", {}),
                    allowed_types=allowed_types,
                ),
            )

    def __init__(
        self,
        workflow: Workflow,
        *,
        id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        context_providers: Sequence[ContextProvider] | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize the WorkflowAgent.

        Args:
            workflow: The workflow to wrap as an agent.

        Keyword Args:
            id: Unique identifier for the agent. If None, will be generated.
            name: Optional name for the agent.
            description: Optional description of the agent.
            context_providers: Optional sequence of context providers. Provider lifecycle hooks
                run, and provider-contributed messages are passed to the workflow. Provider-
                contributed instructions, tools, and chat or function middleware are not
                propagated to executors; configure them on the agents or clients within the
                workflow instead.
            **kwargs: Additional keyword arguments passed to BaseAgent. Middleware stored by
                BaseAgent is not executed by WorkflowAgent; configure middleware on the agents
                or clients within the workflow instead.

        Note:
            Only output events (type='output') and request_info events (type='request_info') from
            the workflow are considered and converted to agent responses of the WorkflowAgent.
            Other workflow events are ignored. Use `output_from` in WorkflowBuilder to control
            which executors' outputs are surfaced as agent responses.
        """
        if id is None:
            id = f"WorkflowAgent_{uuid.uuid4().hex[:8]}"
        # Initialize with standard BaseAgent parameters first
        # Validate the workflow's start executor can handle agent-facing message inputs
        try:
            start_executor = workflow.get_start_executor()
        except KeyError as exc:  # Defensive: workflow lacks a configured entry point
            raise ValueError("Workflow's start executor is not defined.") from exc

        if not any(is_type_compatible(list[Message], input_type) for input_type in start_executor.input_types):
            raise ValueError("Workflow's start executor cannot handle list[Message]")

        super().__init__(
            id=id,
            name=name,
            description=description,
            context_providers=context_providers,
            **kwargs,
        )
        self._workflow: Workflow = workflow

    @property
    def workflow(self) -> Workflow:
        return self._workflow

    # region Run Methods

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[False] = ...,
        session: AgentSession | None = None,
        checkpoint_id: str | None = None,
        checkpoint_storage: CheckpointStorage | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        function_invocation_kwargs: WorkflowInvocationKwargs
        | Mapping[str, Mapping[str, Any]]
        | Mapping[str, Any]
        | None = None,
        client_kwargs: WorkflowInvocationKwargs | Mapping[str, Mapping[str, Any]] | Mapping[str, Any] | None = None,
    ) -> Awaitable[AgentResponse]: ...

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: Literal[True],
        session: AgentSession | None = None,
        checkpoint_id: str | None = None,
        checkpoint_storage: CheckpointStorage | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        function_invocation_kwargs: WorkflowInvocationKwargs
        | Mapping[str, Mapping[str, Any]]
        | Mapping[str, Any]
        | None = None,
        client_kwargs: WorkflowInvocationKwargs | Mapping[str, Mapping[str, Any]] | Mapping[str, Any] | None = None,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse]: ...

    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        checkpoint_id: str | None = None,
        checkpoint_storage: CheckpointStorage | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        function_invocation_kwargs: WorkflowInvocationKwargs
        | Mapping[str, Mapping[str, Any]]
        | Mapping[str, Any]
        | None = None,
        client_kwargs: WorkflowInvocationKwargs | Mapping[str, Mapping[str, Any]] | Mapping[str, Any] | None = None,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse] | Awaitable[AgentResponse]:
        """Get a response from the workflow agent.

        Args:
            messages: The message(s) to send to the workflow. Required for new runs,
                could be None if only restoring the underlying workflow from a checkpoint.

        Keyword Args:
            stream: If True, returns an async iterable of updates. If False (default),
                returns an awaitable AgentResponse.
            session: The agent session for conversation context.
            checkpoint_id: ID of checkpoint to restore from. If provided, the workflow
                resumes from this checkpoint instead of starting fresh.
            checkpoint_storage: Runtime checkpoint storage. When provided with checkpoint_id,
                used to load and restore the checkpoint. When provided without checkpoint_id,
                enables checkpointing for this run.
            tools: Tools available to agents inside the workflow for this run.
            function_invocation_kwargs: Keyword arguments forwarded to tool invocations in
                subagents. Either a mapping of agent name/executor id to kwargs, or a flat
                mapping of kwargs for all tool invocations.
            client_kwargs: Keyword arguments forwarded to chat client calls in
                subagents. Either a mapping of agent name/executor id to kwargs, or a flat
                mapping of kwargs for all chat client calls.

        Returns:
            When stream=True: An AsyncIterable[AgentResponseUpdate] for streaming updates.
            When stream=False: An Awaitable[AgentResponse] with the complete response.

            Output events (type='output') from the workflow will be converted to ChatMessages
            or AgentResponseUpdate objects. Request info events (type='request_info') will be
            converted to function call and approval request contents.
        """
        if messages is None:
            messages = []
        response_id = str(uuid.uuid4())
        if stream:
            return ResponseStream(
                self._run_stream_impl(
                    messages,
                    response_id,
                    session,
                    checkpoint_id,
                    checkpoint_storage,
                    tools=tools,
                    function_invocation_kwargs=function_invocation_kwargs,
                    client_kwargs=client_kwargs,
                ),
                finalizer=AgentResponse.from_updates,
            )
        return self._run_impl(
            messages,
            response_id,
            session,
            checkpoint_id,
            checkpoint_storage,
            tools=tools,
            function_invocation_kwargs=function_invocation_kwargs,
            client_kwargs=client_kwargs,
        )

    async def _run_impl(
        self,
        messages: AgentRunInputs,
        response_id: str,
        session: AgentSession | None,
        checkpoint_id: str | None = None,
        checkpoint_storage: CheckpointStorage | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        function_invocation_kwargs: WorkflowInvocationKwargs
        | Mapping[str, Mapping[str, Any]]
        | Mapping[str, Any]
        | None = None,
        client_kwargs: WorkflowInvocationKwargs | Mapping[str, Mapping[str, Any]] | Mapping[str, Any] | None = None,
    ) -> AgentResponse:
        """Internal implementation of non-streaming execution.

        Args:
            messages: Normalized input messages to process.
            response_id: The unique response ID for this workflow execution.
            session: The agent session for conversation context.
            checkpoint_id: ID of checkpoint to restore from.
            checkpoint_storage: Runtime checkpoint storage.
            tools: Tools available to agents inside the workflow for this run.
            function_invocation_kwargs: Optional kwargs for tool invocations.
            client_kwargs: Optional kwargs for chat client calls.

        Returns:
            An AgentResponse representing the workflow execution results.
        """
        input_messages = normalize_messages_input(messages)

        if (
            not any(
                provider.load_messages for provider in self.context_providers if isinstance(provider, HistoryProvider)
            )
            and session is not None
        ):
            self.context_providers.append(InMemoryHistoryProvider())

        provider_session = session
        if provider_session is None and self.context_providers:
            provider_session = AgentSession()

        # run the context providers with the session
        session_context = SessionContext(
            session_id=provider_session.session_id if provider_session else None,
            service_session_id=provider_session.service_session_id if provider_session else None,
            input_messages=input_messages or [],
            options={},
        )
        for provider in self.context_providers:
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
        # combine the messages
        session_messages: list[Message] = session_context.get_messages(include_input=True)

        output_events: list[WorkflowEvent[Any]] = []
        async for event in self._run_core(
            session_messages,
            checkpoint_id,
            checkpoint_storage,
            streaming=False,
            tools=tools,
            function_invocation_kwargs=function_invocation_kwargs,
            client_kwargs=client_kwargs,
        ):
            if event.type in AGENT_FORWARDED_EVENT_TYPES:
                output_events.append(event)

        result = self._convert_workflow_events_to_agent_response(response_id, output_events)

        # Set the response on the context so after_run providers (e.g. InMemoryHistoryProvider)
        # can persist the response messages alongside input messages.
        session_context._response = result  # type: ignore[assignment]

        await self._run_after_providers(session=provider_session, context=session_context)
        return result

    async def _run_stream_impl(
        self,
        messages: AgentRunInputs,
        response_id: str,
        session: AgentSession | None,
        checkpoint_id: str | None = None,
        checkpoint_storage: CheckpointStorage | None = None,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        function_invocation_kwargs: WorkflowInvocationKwargs
        | Mapping[str, Mapping[str, Any]]
        | Mapping[str, Any]
        | None = None,
        client_kwargs: WorkflowInvocationKwargs | Mapping[str, Mapping[str, Any]] | Mapping[str, Any] | None = None,
    ) -> AsyncIterable[AgentResponseUpdate]:
        """Internal implementation of streaming execution.

        Args:
            messages: Input messages to process.
            response_id: The unique response ID for this workflow execution.
            session: The agent session for conversation context.
            checkpoint_id: ID of checkpoint to restore from.
            checkpoint_storage: Runtime checkpoint storage.
            tools: Tools available to agents inside the workflow for this run.
            function_invocation_kwargs: Optional kwargs for tool invocations.
            client_kwargs: Optional kwargs for chat client calls.

        Yields:
            AgentResponseUpdate objects representing the workflow execution progress.
        """
        input_messages = normalize_messages_input(messages)

        if (
            not any(
                provider.load_messages for provider in self.context_providers if isinstance(provider, HistoryProvider)
            )
            and session is not None
        ):
            self.context_providers.append(InMemoryHistoryProvider())

        provider_session = session
        if provider_session is None and self.context_providers:
            provider_session = AgentSession()

        # run the context providers with the session
        session_context = SessionContext(
            session_id=provider_session.session_id if provider_session else None,
            service_session_id=provider_session.service_session_id if provider_session else None,
            input_messages=input_messages or [],
            options={},
        )
        for provider in self.context_providers:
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
        # combine the messages

        session_messages: list[Message] = session_context.get_messages(include_input=True)
        all_updates: list[AgentResponseUpdate] = []
        role_gate = _StreamingRoleGate()
        current_message: tuple[str | None, str] | None = None
        author: str | None = None
        agent_id: str | None = None
        source_response_id: str | None = None
        async for event in self._run_core(
            session_messages,
            checkpoint_id,
            checkpoint_storage,
            streaming=True,
            tools=tools,
            function_invocation_kwargs=function_invocation_kwargs,
            client_kwargs=client_kwargs,
        ):
            updates = self._convert_workflow_event_to_agent_response_updates(response_id, event, role_gate)
            for update in updates:
                if isinstance(event.data, AgentResponseUpdate) and update.message_id:
                    message = (event.executor_id, update.message_id)
                    if (
                        message != current_message
                        or (agent_id and update.agent_id and agent_id != update.agent_id)
                        or (source_response_id and update.response_id and source_response_id != update.response_id)
                    ):
                        author = agent_id = source_response_id = None
                    if author and not event.data.author_name:
                        update.author_name = author
                    current_message = message
                    author = update.author_name
                    agent_id = update.agent_id or agent_id
                    source_response_id = update.response_id or source_response_id
                elif update.message_id or update.author_name:
                    # A usage-only update leaves the current message in progress.
                    current_message = None
                all_updates.append(update)
                yield update

        # Build the final response from collected updates so after_run providers
        # (e.g. InMemoryHistoryProvider) can persist the response messages.
        session_context._response = AgentResponse.from_updates(all_updates)  # type: ignore[assignment]

        await self._run_after_providers(session=provider_session, context=session_context)

    async def _run_core(
        self,
        input_messages: Sequence[Message],
        checkpoint_id: str | None,
        checkpoint_storage: CheckpointStorage | None,
        streaming: bool,
        tools: ToolTypes | Callable[..., Any] | Sequence[ToolTypes | Callable[..., Any]] | None = None,
        function_invocation_kwargs: WorkflowInvocationKwargs
        | Mapping[str, Mapping[str, Any]]
        | Mapping[str, Any]
        | None = None,
        client_kwargs: WorkflowInvocationKwargs | Mapping[str, Mapping[str, Any]] | Mapping[str, Any] | None = None,
    ) -> AsyncIterable[WorkflowEvent]:
        """Core implementation that yields workflow events for both streaming and non-streaming modes.

        Args:
            input_messages: Normalized input messages to process.
            checkpoint_id: ID of checkpoint to restore from.
            checkpoint_storage: Runtime checkpoint storage.
            streaming: Whether to use streaming workflow methods.
            tools: Tools available to agents inside the workflow for this run.
            function_invocation_kwargs: Optional kwargs for tool invocations.
            client_kwargs: Optional kwargs for chat client calls.

        Yields:
            WorkflowEvent objects from the workflow execution.
        """
        # Restore the workflow state if a checkpoint is provided
        if checkpoint_id is not None:
            if checkpoint_storage is None:
                raise AgentInvalidRequestException("checkpoint_storage must be provided when checkpoint_id is provided")
            logger.debug(f"Restoring workflow from checkpoint {checkpoint_id}")
            # Restore the workflow from checkpoint
            if streaming:
                async for _ in self.workflow.run(
                    stream=True,
                    checkpoint_id=checkpoint_id,
                    checkpoint_storage=checkpoint_storage,
                    tools=tools,
                ):
                    pass
            else:
                _ = await self.workflow.run(
                    checkpoint_id=checkpoint_id,
                    checkpoint_storage=checkpoint_storage,
                    tools=tools,
                )
            if not input_messages:
                logger.info("No input messages provided; the workflow has been restored to the checkpoint state.")
                return

        final_state = self._workflow.status
        logger.debug(f"Workflow state: {final_state}")

        if final_state == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS:
            # Extract function responses from input messages, and ensure that
            # only function responses are present in messages if there is any
            # pending request.
            # NOTE: It is possible that some pending requests are not fulfilled,
            # and we will let the workflow to handle this -- the agent does not
            # have an opinion on this.
            pending_requests = await self.workflow._runner_context.get_pending_request_info_events()  # pyright: ignore[reportPrivateUsage]
            function_responses = self._extract_function_responses(input_messages, pending_requests)
            if streaming:
                async for event in self.workflow.run(
                    responses=function_responses,
                    stream=True,
                    checkpoint_storage=checkpoint_storage,
                    tools=tools,
                    function_invocation_kwargs=function_invocation_kwargs,
                    client_kwargs=client_kwargs,
                ):
                    yield event
            else:
                for event in await self.workflow.run(
                    responses=function_responses,
                    checkpoint_storage=checkpoint_storage,
                    tools=tools,
                    function_invocation_kwargs=function_invocation_kwargs,
                    client_kwargs=client_kwargs,
                ):
                    yield event
        elif final_state == WorkflowRunState.IDLE:
            if streaming:
                async for event in self.workflow.run(
                    message=input_messages,
                    stream=True,
                    checkpoint_storage=checkpoint_storage,
                    tools=tools,
                    function_invocation_kwargs=function_invocation_kwargs,
                    client_kwargs=client_kwargs,
                ):
                    yield event
            else:
                for event in await self.workflow.run(
                    message=input_messages,
                    checkpoint_storage=checkpoint_storage,
                    tools=tools,
                    function_invocation_kwargs=function_invocation_kwargs,
                    client_kwargs=client_kwargs,
                ):
                    yield event
        else:
            raise AgentException(f"The underlying workflow is in an invalid state to restart: {final_state}.")

    # endregion Run Methods

    def _convert_workflow_events_to_agent_response(
        self,
        response_id: str,
        output_events: list[WorkflowEvent[Any]],
    ) -> AgentResponse:
        """Convert a list of workflow events to an AgentResponse.

        Caller-facing workflow events are forwarded as agent messages. Terminal and
        intermediate event payloads keep their original content types.
        """
        messages: list[Message] = []
        raw_representations: list[object] = []
        merged_usage: UsageDetails | None = None
        latest_created_at: str | None = None

        for output_event in output_events:
            if output_event.type == "request_info":
                request_content = self._process_request_info_event(output_event)
                messages.append(
                    Message(
                        contents=[request_content],
                        role="assistant",
                        author_name=output_event.source_executor_id,
                        message_id=str(uuid.uuid4()),
                        raw_representation=output_event,
                    )
                )
                raw_representations.append(output_event)
            else:
                data = output_event.data
                # Anything that isn't `output` is intermediate — this branch only sees
                # events that already passed the lifecycle filter and weren't request_info.
                is_intermediate = output_event.type != "output"

                if isinstance(data, AgentResponseUpdate):
                    # AgentResponseUpdate is a streaming-only payload. Accepting it
                    # in non-streaming runs would make message ordering depend on
                    # partial chunks for both terminal and intermediate events.
                    event_label = "Intermediate" if is_intermediate else "Output"
                    raise AgentInvalidRequestException(
                        f"{event_label} event with AgentResponseUpdate data cannot be emitted "
                        "in non-streaming mode. Please ensure executors emit AgentResponse "
                        "for non-streaming workflows."
                    )

                if isinstance(data, AgentResponse):
                    # Only caller-facing assistant messages survive; see
                    # _caller_facing_messages for the full policy. Usage and creation
                    # time describe the billed child-agent call itself, so they merge
                    # even when every message of the response was filtered out.
                    assistant_messages = _caller_facing_messages(data.messages)
                    messages.extend(assistant_messages)
                    if assistant_messages:
                        raw_representations.append(data.raw_representation)
                    merged_usage = add_usage_details(merged_usage, data.usage_details)
                    latest_created_at = (
                        data.created_at
                        if not latest_created_at
                        else max(latest_created_at, data.created_at)
                        if data.created_at
                        else latest_created_at
                    )
                elif isinstance(data, Message):
                    if data.role == "assistant" and not _contains_internal_call_content(data.contents):
                        messages.append(data)
                        raw_representations.append(data.raw_representation)
                elif is_instance_of(data, list[Message]):
                    chat_messages = cast(list[Message], data)
                    # Only caller-facing assistant messages survive; see
                    # _caller_facing_messages for the full policy.
                    assistant_messages = _caller_facing_messages(chat_messages)
                    if assistant_messages:
                        messages.extend(assistant_messages)
                        # raw_representation of a filtered list must not leak the
                        # non-assistant entries the public messages list dropped.
                        if len(assistant_messages) == len(chat_messages):
                            raw_representations.append(data)
                        else:
                            raw_representations.extend(msg.raw_representation for msg in assistant_messages)
                else:
                    contents = self._extract_contents(data)
                    if not contents:
                        continue

                    messages.append(
                        Message(
                            contents=contents,
                            role="assistant",
                            author_name=output_event.executor_id,
                            message_id=str(uuid.uuid4()),
                            raw_representation=data,
                        )
                    )
                    raw_representations.append(data)

        return AgentResponse(
            messages=messages,
            response_id=response_id,
            created_at=latest_created_at,
            usage_details=merged_usage,
            raw_representation=raw_representations,
        )

    def _convert_workflow_event_to_agent_response_updates(
        self,
        response_id: str,
        event: WorkflowEvent[Any],
        role_gate: _StreamingRoleGate,
    ) -> list[AgentResponseUpdate]:
        """Convert a workflow event to a list of AgentResponseUpdate objects.

        Forwarding rule:

        - ``type='output'`` — terminal user-facing emission. Forwarded as-is.
        - ``type='intermediate'`` (and the deprecated ``type='data'``) — forwarded
          as-is.
        - ``type='request_info'`` — request-info translation (unchanged).
        - Everything else (lifecycle, diagnostics, executor bookkeeping,
          orchestration-internal events like ``group_chat``/``handoff_sent``/
          ``magentic_orchestrator``) is dropped.
        """
        # TODO(evmattso): https://github.com/microsoft/agent-framework/issues/5885
        if event.type not in AGENT_FORWARDED_EVENT_TYPES:
            return []

        if event.type != "request_info":
            data = event.data
            executor_id = event.executor_id

            if isinstance(data, AgentResponseUpdate):
                # Filter out non-assistant updates (e.g. user input echoed back).
                # Role-less continuation chunks inherit the last declared role from
                # the gate, and updates carrying function-call envelopes are dropped
                # so their orphaned calls cannot be persisted by from_updates.
                if not role_gate.should_forward(data.role, data.message_id) or _contains_internal_call_content(
                    data.contents
                ):
                    return []
                # Construct a fresh AgentResponseUpdate so we don't mutate a payload
                # that AgentExecutor still holds a reference to in its `updates` list.
                update = AgentResponseUpdate(
                    contents=list(data.contents),
                    role=data.role,
                    author_name=data.author_name or executor_id,
                    agent_id=data.agent_id,
                    response_id=data.response_id,
                    message_id=data.message_id,
                    merge_mode=data.merge_mode,
                    created_at=data.created_at,
                    # The attribute is typed wider than the constructor accepts (custom
                    # connectors may set any string); forward the value unchanged.
                    finish_reason=cast(FinishReasonLiteral | FinishReason | None, data.finish_reason),
                    continuation_token=data.continuation_token,
                    additional_properties=dict(data.additional_properties)
                    if data.additional_properties is not None
                    else None,
                    raw_representation=data.raw_representation,
                )
                _copy_operation_state(data, update)
                return [update]
            if isinstance(data, AgentResponse):
                # Convert each caller-facing assistant message to an AgentResponseUpdate
                updates: list[AgentResponseUpdate] = []
                for msg in _caller_facing_messages(data.messages):
                    updates.append(
                        AgentResponseUpdate(
                            contents=list(msg.contents),
                            role=msg.role,
                            author_name=msg.author_name or executor_id,
                            response_id=data.response_id or response_id,
                            message_id=msg.message_id or str(uuid.uuid4()),
                            created_at=data.created_at
                            or datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                            raw_representation=msg,
                        )
                    )
                if not updates and data.usage_details is not None:
                    # No message is shown to the caller, but the tokens were still spent. Without a
                    # message_id or author_name this update joins the message in progress instead of
                    # starting a new one.
                    updates.append(
                        AgentResponseUpdate(
                            contents=[],
                            role="assistant",
                            response_id=data.response_id or response_id,
                            created_at=data.created_at
                            or datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        )
                    )
                if updates:
                    updates[-1].agent_id = data.agent_id
                    updates[-1].finish_reason = data.finish_reason
                    updates[-1].continuation_token = data.continuation_token
                    _copy_operation_state(cast(AgentResponse[Any], data), updates[-1])
                    updates[-1].additional_properties = dict(data.additional_properties)
                    # Updates carry usage as content; without it the streamed response loses the token counts.
                    if data.usage_details is not None:
                        updates[-1].contents.append(Content.from_usage(data.usage_details))
                return updates
            if isinstance(data, Message):
                if data.role != "assistant" or _contains_internal_call_content(data.contents):
                    return []
                return [
                    AgentResponseUpdate(
                        contents=list(data.contents),
                        role=data.role,
                        author_name=data.author_name or executor_id,
                        response_id=response_id,
                        message_id=str(uuid.uuid4()),
                        created_at=datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        raw_representation=data,
                    )
                ]
            if is_instance_of(data, list[Message]):
                # Convert each caller-facing assistant Message to an AgentResponseUpdate
                chat_messages = cast(list[Message], data)
                updates = []
                for msg in _caller_facing_messages(chat_messages):
                    updates.append(
                        AgentResponseUpdate(
                            contents=list(msg.contents),
                            role=msg.role,
                            author_name=msg.author_name or executor_id,
                            response_id=response_id,
                            message_id=msg.message_id or str(uuid.uuid4()),
                            created_at=datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                            raw_representation=msg,
                        )
                    )
                return updates
            contents = self._extract_contents(data)
            if not contents:
                return []
            return [
                AgentResponseUpdate(
                    contents=contents,
                    role="assistant",
                    author_name=executor_id,
                    response_id=response_id,
                    message_id=str(uuid.uuid4()),
                    created_at=datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    raw_representation=data,
                )
            ]

        if event.type == "request_info":
            request_content = self._process_request_info_event(event)
            return [
                AgentResponseUpdate(
                    contents=[request_content],
                    role="assistant",
                    author_name=self.name,
                    response_id=response_id,
                    message_id=str(uuid.uuid4()),
                    created_at=datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    raw_representation=event,
                )
            ]

        # Ignore workflow-internal events
        return []

    def _process_request_info_event(
        self,
        event: WorkflowEvent[Any],
    ) -> Content:
        """Convert a request_info event to caller-facing content.

        Args:
            event: A WorkflowEvent with type='request_info'.

        Returns:
            Specialized user-input request content unchanged, or a `function_call` envelope for generic requests.

        Note:
            Text requests use the function-call envelope so callers can reply with a matching function result.
        """
        if isinstance(event.data, Content) and event.data.user_input_request and event.data.type != "text":
            # Preserve specialized requests that callers already understand how to present.
            return event.data

        request_id = event.request_id
        args = self.RequestInfoFunctionArgs(request_id=request_id, request_event=event).to_dict()

        return Content.from_function_call(
            call_id=request_id,
            name=self.REQUEST_INFO_FUNCTION_NAME,
            arguments=args,
        )

    def _extract_function_responses(
        self,
        input_messages: Sequence[Message],
        pending_requests: Mapping[str, WorkflowEvent[Any]] | None = None,
    ) -> dict[str, Any]:
        """Extract pending function or computer responses from input messages.

        The responses are for pending requests that the workflow is waiting on, and
        will be passed to the workflow. The pending requests are processed to either
        specialized user-input content or a `function_call` by `_process_request_info_event`.
        """
        pending_requests = pending_requests or {}
        function_responses: dict[str, Any] = {}
        for message in input_messages:
            for content in message.contents:
                if content.type == "function_approval_response":
                    request_id = content.id
                    if request_id is None:
                        raise AgentInvalidResponseException("Function approval response is missing its request ID.")
                    function_responses[request_id] = content
                elif content.type == "function_result":
                    request_id = content.call_id
                    if request_id is None:
                        raise AgentInvalidResponseException("Function result is missing its call ID.")
                    response_request_id = request_id
                    pending_request = pending_requests.get(response_request_id)
                    if pending_request is None:
                        matching_requests = [
                            (pending_id, pending_event)
                            for pending_id, pending_event in pending_requests.items()
                            if isinstance(pending_event.data, Content)
                            and pending_event.data.type == "function_call"
                            and pending_event.data.call_id == request_id
                        ]
                        if len(matching_requests) == 1:
                            response_request_id, pending_request = matching_requests[0]
                    response_data = (
                        content
                        if pending_request is not None
                        and pending_request.response_type is Content
                        and isinstance(pending_request.data, Content)
                        and pending_request.data.type == "function_call"
                        else content.result
                    )
                    function_responses[response_request_id] = response_data
                elif content.type == "computer_tool_result":
                    if not content.call_id:
                        raise AgentInvalidResponseException("Computer result is missing its call ID.")
                    matching_requests = [
                        pending_id
                        for pending_id, pending_event in pending_requests.items()
                        if isinstance(pending_event.data, Content)
                        and pending_event.data.type == "computer_tool_call"
                        and pending_event.data.call_id == content.call_id
                    ]
                    if len(matching_requests) != 1:
                        raise AgentInvalidResponseException(
                            f"Computer result for call {content.call_id!r} must match exactly one pending request."
                        )
                    function_responses[matching_requests[0]] = content
                else:
                    raise AgentInvalidResponseException(
                        "Unexpected content type while awaiting request info responses."
                    )

        return function_responses

    def _extract_contents(self, data: Any) -> list[Content]:
        """Recursively extract Content from workflow output data."""
        if isinstance(data, list):
            return [c for item in data for c in self._extract_contents(item)]  # type: ignore
        if isinstance(data, Content):
            return [data]
        if isinstance(data, str):
            return [Content.from_text(text=data)]
        return [Content.from_text(text=str(data))]

    class _ResponseState(TypedDict):
        """State for grouping response updates by message_id."""

        by_msg: dict[str, list[AgentResponseUpdate]]
        dangling: list[AgentResponseUpdate]

    @staticmethod
    def merge_updates(updates: list[AgentResponseUpdate], response_id: str) -> AgentResponse:
        """Merge streaming updates into a single AgentResponse.

        Behavior:
        - Group updates by response_id; within each response_id, group by message_id and keep a dangling bucket for
          updates without message_id.
        - Convert each group (per message and dangling) into an intermediate AgentResponse via
          AgentResponse.from_updates, then sort by created_at and merge.
        - Append messages from updates without any response_id at the end (global dangling), while aggregating metadata.

        Args:
            updates: The list of AgentResponseUpdate objects to merge.
            response_id: The response identifier to set on the returned AgentResponse.

        Returns:
            An AgentResponse with messages in processing order and aggregated metadata.
        """
        # PHASE 1: GROUP UPDATES BY RESPONSE_ID AND MESSAGE_ID
        # First pass: build call_id -> response_id map from FunctionCallContent updates
        call_id_to_response_id: dict[str, str] = {}
        for u in updates:
            if u.response_id:
                for content in u.contents:
                    if content.type == "function_call" and content.call_id:
                        call_id_to_response_id[content.call_id] = u.response_id

        # Second pass: group updates, associating FunctionResultContent with their calls
        states: dict[str, WorkflowAgent._ResponseState] = {}
        global_dangling: list[AgentResponseUpdate] = []

        for u in updates:
            effective_response_id = u.response_id
            # If no response_id, check if this is a FunctionResultContent that matches a call
            if not effective_response_id:
                for content in u.contents:
                    if content.type == "function_result" and content.call_id:
                        effective_response_id = call_id_to_response_id.get(content.call_id)
                        if effective_response_id:
                            break

            if effective_response_id:
                state = states.setdefault(effective_response_id, {"by_msg": {}, "dangling": []})
                by_msg = state["by_msg"]
                dangling = state["dangling"]
                if u.message_id:
                    by_msg.setdefault(u.message_id, []).append(u)
                else:
                    dangling.append(u)
            else:
                global_dangling.append(u)

        # HELPER FUNCTIONS
        def _parse_dt(value: str | None) -> tuple[int, datetime | str | None]:
            if not value:
                return (1, None)
            v = value
            if v.endswith("Z"):
                v = v[:-1] + "+00:00"
            try:
                return (0, datetime.fromisoformat(v))
            except Exception:
                return (0, v)

        def _merge_responses(current: AgentResponse | None, incoming: AgentResponse) -> AgentResponse:
            if current is None:
                return incoming
            raw_list: list[object] = []

            def _add_raw(value: object) -> None:
                if isinstance(value, list):
                    raw_list.extend(cast(list[object], value))
                else:
                    raw_list.append(value)

            if current.raw_representation is not None:
                _add_raw(current.raw_representation)
            if incoming.raw_representation is not None:
                _add_raw(incoming.raw_representation)
            return AgentResponse(
                messages=(current.messages or []) + (incoming.messages or []),
                response_id=current.response_id or incoming.response_id,
                created_at=incoming.created_at or current.created_at,
                usage_details=add_usage_details(current.usage_details, incoming.usage_details),
                raw_representation=raw_list if raw_list else None,
                additional_properties=merge_additional_properties(
                    current.additional_properties,
                    incoming.additional_properties,
                ),
            )

        # PHASE 2: CONVERT GROUPED UPDATES TO RESPONSES AND MERGE
        final_messages: list[Message] = []
        merged_usage: UsageDetails | None = None
        latest_created_at: str | None = None
        merged_additional_properties: dict[str, Any] | None = None
        raw_representations: list[object] = []

        for grouped_response_id in states:
            state = states[grouped_response_id]
            by_msg = state["by_msg"]
            dangling = state["dangling"]

            per_message_responses: list[AgentResponse] = []
            for _, msg_updates in by_msg.items():
                if msg_updates:
                    per_message_responses.append(AgentResponse.from_updates(msg_updates))
            if dangling:
                per_message_responses.append(AgentResponse.from_updates(dangling))

            per_message_responses.sort(key=lambda r: _parse_dt(r.created_at))

            aggregated: AgentResponse | None = None
            for resp in per_message_responses:
                if resp.response_id and grouped_response_id and resp.response_id != grouped_response_id:
                    resp.response_id = grouped_response_id
                aggregated = _merge_responses(aggregated, resp)

            if aggregated:
                final_messages.extend(aggregated.messages)
                if aggregated.usage_details:
                    merged_usage = add_usage_details(merged_usage, aggregated.usage_details)
                if aggregated.created_at and (
                    not latest_created_at or _parse_dt(aggregated.created_at) > _parse_dt(latest_created_at)
                ):
                    latest_created_at = aggregated.created_at
                if aggregated.additional_properties:
                    merged_additional_properties = merge_additional_properties(
                        merged_additional_properties,
                        aggregated.additional_properties,
                    )
                raw_value = aggregated.raw_representation
                if raw_value:
                    cast_value = cast(object | list[object], raw_value)
                    if isinstance(cast_value, list):
                        raw_representations.extend(cast(list[object], cast_value))
                    else:
                        raw_representations.append(cast_value)

        # PHASE 3: HANDLE GLOBAL DANGLING UPDATES (NO RESPONSE_ID)
        # These are updates that couldn't be associated with any response_id
        # (e.g., orphan FunctionResultContent with no matching FunctionCallContent)
        if global_dangling:
            flattened = AgentResponse.from_updates(global_dangling)
            final_messages.extend(flattened.messages)
            if flattened.usage_details:
                merged_usage = add_usage_details(merged_usage, flattened.usage_details)
            if flattened.created_at and (
                not latest_created_at or _parse_dt(flattened.created_at) > _parse_dt(latest_created_at)
            ):
                latest_created_at = flattened.created_at
            if flattened.additional_properties:
                merged_additional_properties = merge_additional_properties(
                    merged_additional_properties,
                    flattened.additional_properties,
                )
            flat_raw = flattened.raw_representation
            if flat_raw:
                cast_flat = cast(object | list[object], flat_raw)
                if isinstance(cast_flat, list):
                    raw_representations.extend(cast(list[object], cast_flat))
                else:
                    raw_representations.append(cast_flat)

        # PHASE 4: CONSTRUCT FINAL RESPONSE WITH INPUT RESPONSE_ID
        return AgentResponse(
            messages=final_messages,
            response_id=response_id,
            created_at=latest_created_at,
            usage_details=merged_usage,
            raw_representation=raw_representations if raw_representations else None,
            additional_properties=merged_additional_properties,
        )
