# Copyright (c) Microsoft. All rights reserved.

import copy
import inspect
import logging
import sys
import weakref
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Never, cast

from typing_extensions import TypedDict

from agent_framework import Content

from .._agents import SupportsAgentRun
from .._sessions import (
    _WORKFLOW_DEFER_COMPUTER_FUNCTION_RESULTS_KEY,  # pyright: ignore[reportPrivateUsage]
    AgentSession,
    AgentSessionDict,
    InMemoryHistoryProvider,
    _paired_local_function_results,  # pyright: ignore[reportPrivateUsage]
)
from .._tools import (
    _is_hosted_tool_approval,  # pyright: ignore[reportPrivateUsage]
    _load_pending_approval_requests,  # pyright: ignore[reportPrivateUsage]
    _save_pending_approval_requests,  # pyright: ignore[reportPrivateUsage]
)
from .._types import (
    _EVALUATION_TOOLS_METADATA_KEY,  # pyright: ignore[reportPrivateUsage]
    AgentResponse,
    AgentResponseUpdate,
    Message,
    ResponseStream,
    _CumulativeUsageProjector,  # pyright: ignore[reportPrivateUsage]
    _get_operation_state,  # pyright: ignore[reportPrivateUsage]
    _set_operation_state,  # pyright: ignore[reportPrivateUsage]
)
from ..exceptions import AgentInvalidResponseException, WorkflowCheckpointException
from ._agent_utils import prepare_agent_run_args, resolve_agent_id, resolve_executor_kwargs
from ._const import INTERNAL_SOURCE_ID, RESOLVED_WORKFLOW_RUN_KWARGS_KEY, WORKFLOW_RUN_KWARGS_KEY
from ._events import WorkflowEvent, _framework_event_origin  # pyright: ignore[reportPrivateUsage]
from ._executor import Executor, handler
from ._message_utils import normalize_messages_input
from ._request_info_mixin import response_handler
from ._typing_utils import is_chat_agent
from ._workflow_context import WorkflowContext

if sys.version_info >= (3, 12):
    from typing import override  # pragma: no cover
else:
    from typing_extensions import override  # pragma: no cover

logger = logging.getLogger(__name__)


class _WorkflowApprovalResponse(Content):
    """A local approval edit validated by the adapter, including on checkpoint replay."""


def _validate_computer_tool_result(request: Content, response: Content) -> None:
    if response.type != "computer_tool_result" or response.call_id != request.call_id:
        raise AgentInvalidResponseException("Computer result must match its pending computer call ID.")
    pending_check_ids = {check["id"] for check in request.pending_safety_checks or []}
    acknowledged_check_ids = {check["id"] for check in response.acknowledged_safety_checks or []}
    if pending_check_ids != acknowledged_check_ids:
        raise AgentInvalidResponseException(
            "Computer result must explicitly acknowledge exactly the pending safety checks."
        )


class AgentExecutorCheckpointState(TypedDict, total=False):
    """Public schema for state saved and restored by :class:`AgentExecutor`.

    Stored under ``WorkflowCheckpoint.state["_executor_state"][executor_id]``.

    ``on_checkpoint_save`` always writes every key below. Restore accepts partial
    mappings for backward compatibility: missing keys reset to empty defaults.
    Unknown keys are ignored so newer writers remain readable by older runtimes.

    Compatibility:
        - Add fields as ``total=False`` / ``NotRequired`` and treat absence as default.
        - Do not rename or change the meaning of existing keys without a migration path.
        - Custom executors should define their own TypedDict (or equivalent) and validate
          types in ``on_checkpoint_restore``; prefer
          :class:`~agent_framework.exceptions.WorkflowCheckpointException` for malformed data.

    Keys:
        cache: Messages buffered between runs before the next agent invocation.
        full_conversation: Prior inputs plus assistant/tool outputs after the last run.
        agent_session: Serialized session payload (:class:`~agent_framework._sessions.AgentSessionDict`).
        pending_agent_requests: In-flight agent-owned user-input requests by request id.
        pending_responses_to_agent: Queued content responses waiting to be sent to the agent.
        pending_request_order: Original request IDs for the current batch, including resolved requests.
    """

    cache: list[Message]
    full_conversation: list[Message]
    agent_session: AgentSessionDict
    pending_agent_requests: dict[str, Content]
    pending_responses_to_agent: list[Content]
    pending_request_order: list[str]


def _validate_agent_executor_checkpoint_state(state: Mapping[str, Any]) -> None:
    """Raise :class:`WorkflowCheckpointException` when checkpoint payload types are wrong."""
    if not isinstance(state, Mapping):
        raise WorkflowCheckpointException(
            f"AgentExecutor checkpoint state must be a mapping, got {type(state).__name__}."
        )

    message_list_keys = ("cache", "full_conversation")
    for key in message_list_keys:
        if key not in state or state[key] is None:
            continue
        value = state[key]
        if not isinstance(value, list):
            raise WorkflowCheckpointException(
                f"AgentExecutor checkpoint field '{key}' must be a list, got {type(value).__name__}."
            )
        messages = cast(list[Any], value)
        for index, item in enumerate(messages):
            if not isinstance(item, Message):
                raise WorkflowCheckpointException(
                    f"AgentExecutor checkpoint field '{key}'[{index}] must be Message, got {type(item).__name__}."
                )

    if (responses_raw := state.get("pending_responses_to_agent")) is not None:
        if not isinstance(responses_raw, list):
            raise WorkflowCheckpointException(
                "AgentExecutor checkpoint field 'pending_responses_to_agent' must be a list, "
                f"got {type(responses_raw).__name__}."
            )
        responses = cast(list[Any], responses_raw)
        for index, item in enumerate(responses):
            if not isinstance(item, Content):
                raise WorkflowCheckpointException(
                    "AgentExecutor checkpoint field "
                    f"'pending_responses_to_agent'[{index}] must be Content, "
                    f"got {type(item).__name__}."
                )

    if (pending_raw := state.get("pending_agent_requests")) is not None:
        if not isinstance(pending_raw, dict):
            raise WorkflowCheckpointException(
                "AgentExecutor checkpoint field 'pending_agent_requests' must be a dict, "
                f"got {type(pending_raw).__name__}."
            )
        pending = cast(dict[Any, Any], pending_raw)
        for request_id, content in pending.items():
            if not isinstance(request_id, str):
                raise WorkflowCheckpointException(
                    "AgentExecutor checkpoint field 'pending_agent_requests' keys must be str, "
                    f"got {type(request_id).__name__}."
                )
            if not isinstance(content, Content):
                raise WorkflowCheckpointException(
                    "AgentExecutor checkpoint field "
                    f"'pending_agent_requests[{request_id!r}]' must be Content, "
                    f"got {type(content).__name__}."
                )

    if (order_raw := state.get("pending_request_order")) is not None:
        if not isinstance(order_raw, list):
            raise WorkflowCheckpointException(
                "AgentExecutor checkpoint field 'pending_request_order' must be a list, "
                f"got {type(order_raw).__name__}."
            )
        order = cast(list[Any], order_raw)
        for index, request_id in enumerate(order):
            if not isinstance(request_id, str):
                raise WorkflowCheckpointException(
                    "AgentExecutor checkpoint field "
                    f"'pending_request_order'[{index}] must be str, got {type(request_id).__name__}."
                )
        if len(set(order)) != len(order):
            raise WorkflowCheckpointException(
                "AgentExecutor checkpoint field 'pending_request_order' has duplicate IDs."
            )
        if pending_raw and not set(cast("dict[str, Content]", pending_raw)).issubset(order):
            raise WorkflowCheckpointException(
                "AgentExecutor checkpoint field 'pending_request_order' must include every pending request ID."
            )

    if (session_raw := state.get("agent_session")) is not None:
        if not isinstance(session_raw, dict):
            raise WorkflowCheckpointException(
                f"AgentExecutor checkpoint field 'agent_session' must be a dict, got {type(session_raw).__name__}."
            )
        session = cast(dict[str, Any], session_raw)
        session_id = session.get("session_id")
        if not isinstance(session_id, str):
            raise WorkflowCheckpointException(
                "AgentExecutor checkpoint field 'agent_session.session_id' must be a str, "
                f"got {type(session_id).__name__}."
            )
        if "state" in session and session["state"] is not None and not isinstance(session["state"], dict):
            raise WorkflowCheckpointException(
                "AgentExecutor checkpoint field 'agent_session.state' must be a dict, "
                f"got {type(session['state']).__name__}."
            )
        if "service_session_id" in session and session["service_session_id"] is not None:
            service_session_id = session["service_session_id"]
            if not isinstance(service_session_id, (str, Mapping)):
                raise WorkflowCheckpointException(
                    "AgentExecutor checkpoint field 'agent_session.service_session_id' must be "
                    f"str, mapping, or None, got {type(service_session_id).__name__}."
                )
        if "type" in session and session["type"] is not None and not isinstance(session["type"], str):
            raise WorkflowCheckpointException(
                "AgentExecutor checkpoint field 'agent_session.type' must be a str, "
                f"got {type(session['type']).__name__}."
            )


def _accepts_runtime_tools(agent: SupportsAgentRun) -> bool:
    """Return whether the agent run surface accepts a tools keyword."""
    try:
        parameters = inspect.signature(agent.run).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(parameter.name == "tools" or parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters)


@dataclass
class AgentExecutorRequest:
    """A request to an agent executor.

    Attributes:
        messages: A list of chat messages to be processed by the agent.
        should_respond: A flag indicating whether the agent should respond to the messages.
            If False, the messages will be saved to the executor's cache but not sent to the agent.
    """

    messages: list[Message]
    should_respond: bool = True


@dataclass
class AgentExecutorResponse:
    """A response from an agent executor.

    Attributes:
        executor_id: The ID of the executor that generated the response.
        agent_response: The underlying agent run response (unaltered from client).
        full_conversation: The full conversation context (prior inputs + all assistant/tool outputs) that
            should be used when chaining to another AgentExecutor. This prevents downstream agents losing
            user prompts.
    """

    executor_id: str
    agent_response: AgentResponse
    full_conversation: list[Message]

    def with_text(self, text: str) -> "AgentExecutorResponse":
        """Create a new AgentExecutorResponse with replaced text, preserving the conversation history.

        Use this in custom executors that transform agent output text (e.g. upper-casing, summarising)
        when you need downstream AgentExecutors to still have access to the full prior conversation.

        Without this helper, sending a plain ``str`` from a custom executor breaks the context chain:
        the downstream ``AgentExecutor.from_str`` handler only adds that one string to its cache and
        loses all prior messages.  By using ``with_text`` the response type stays
        ``AgentExecutorResponse``, so ``AgentExecutor.from_response`` is invoked instead and the full
        conversation is preserved.

        Args:
            text: The replacement assistant message text.

        Returns:
            A new ``AgentExecutorResponse`` whose ``agent_response`` contains a single assistant
            message with ``text``, and whose ``full_conversation`` is the prior conversation
            (everything before the original agent turn) followed by the new assistant message.

        Example:
            .. code-block:: python

                from agent_framework import AgentExecutorResponse, WorkflowContext, executor


                @executor(
                    id="upper_case_executor",
                    input=AgentExecutorResponse,
                    output=AgentExecutorResponse,
                    workflow_output=str,
                )
                async def upper_case(
                    response: AgentExecutorResponse,
                    ctx: WorkflowContext[AgentExecutorResponse, str],
                ) -> None:
                    upper_text = response.agent_response.text.upper()
                    await ctx.send_message(response.with_text(upper_text))
                    await ctx.yield_output(upper_text)
        """
        new_message = Message("assistant", [text])
        new_agent_response = AgentResponse(messages=[new_message])

        # Strip off the original agent turn and replace with the new text.
        n_agent_messages = len(self.agent_response.messages)
        prior_messages = (
            self.full_conversation[:-n_agent_messages] if n_agent_messages else list(self.full_conversation)
        )
        new_full_conversation = [*prior_messages, new_message]

        return AgentExecutorResponse(
            executor_id=self.executor_id,
            agent_response=new_agent_response,
            full_conversation=new_full_conversation,
        )


class AgentExecutor(Executor):
    """built-in executor that wraps an agent for handling messages.

    AgentExecutor adapts its behavior based on the workflow execution mode:
    - run(stream=True): Emits incremental output events (type='output') as the agent produces tokens
    - run(): Emits a single output event (type='output') containing the complete response

    Use `output_from` in WorkflowBuilder to control whether the AgentResponse
    or AgentResponseUpdate objects are yielded as workflow outputs.

    Messages sent to downstream executors will always be the complete AgentResponse. In
    streaming mode, incremental AgentResponseUpdates will be concatenated to form the full
    response to be sent downstream.

    The executor automatically detects the mode via WorkflowContext.is_streaming().

    In streaming mode, ``replace`` usage in the yielded updates is cumulative from the start of the current
    handler invocation. When one invocation runs the agent more than once, later runs' ``replace`` usage
    snapshots include the usage of the earlier runs. Responses sent downstream keep their per-run usage.

    Each executor keeps one ``AgentSession`` between runs, together with its cached messages and
    pending user-input requests. Conversation history, pending approvals, and standing approval rules live in
    that session, and the session is not tied to a caller. Do not let one executor, or a workflow that holds
    it, serve callers that need independent state. Create the workflow and its executors for each caller or
    conversation instead, and persist continuation through checkpoints.
    """

    def __init__(
        self,
        agent: SupportsAgentRun,
        *,
        session: AgentSession | None = None,
        id: str | None = None,
        context_mode: Literal["full", "last_agent", "custom"] | None = None,
        context_filter: Callable[[list[Message]], list[Message]] | None = None,
        ensure_trailing_user_turn: bool = False,
    ):
        """Initialize the executor with a unique identifier.

        Args:
            agent: The agent to be wrapped by this executor.
            session: The session to use for running the agent. If None, a new session will be created.
            id: A unique identifier for the executor. If None, the agent's name will be used if available.
            context_mode: Configuration for how the executor should manage conversation context upon
                receiving an AgentExecutorResponse as input. Options:
                - "full": append the full conversation (all prior messages + latest agent response) to the
                   cache for the agent run. This is the default mode.
                - "last_agent": provide only the messages from the latest agent response as context for
                   the agent run.
                - "custom": use the provided context_filter function to determine which messages to include
                   as context for the agent run.
            context_filter: A function that takes the full conversation (list of Messages) as input and returns
                a filtered list of Messages to be used as context for the agent run. This is required
                if context_mode is set to "custom".
            ensure_trailing_user_turn: If True, appends a synthetic user continuation message
                ("please continue.") when the cache ends on an assistant message. Some
                chat-completions providers return empty text when the prompt ends on
                ``assistant``. Defaults to False to preserve existing behavior.
        """
        self._ensure_trailing_user_turn = ensure_trailing_user_turn
        # Prefer provided id; else use agent.name if present; else generate deterministic prefix
        exec_id = id or resolve_agent_id(agent)
        if not exec_id:
            raise ValueError("Agent must have a non-empty name or id or an explicit id must be provided.")
        super().__init__(exec_id)
        self._agent = agent
        self._accepts_runtime_tools = _accepts_runtime_tools(agent)
        self._session = session or self._agent.create_session()

        self._pending_agent_requests: dict[str, Content] = {}
        self._pending_responses_to_agent: list[Content] = []
        self._pending_request_order: list[str] = []

        # AgentExecutor maintains an internal cache of messages in between runs
        self._cache: list[Message] = []
        # This tracks the full conversation after each run
        self._full_conversation: list[Message] = []
        # Usage projection of the current handler invocation, keyed by its per-invocation context.
        self._invocation_usage: tuple[weakref.ref[WorkflowContext[Any, Any]], _CumulativeUsageProjector] | None = None

        # Context mode validation
        self._context_mode = context_mode or "full"
        self._context_filter = context_filter
        if self._context_mode not in {"full", "last_agent", "custom"}:
            raise ValueError("context_mode must be one of 'full', 'last_agent', or 'custom'.")
        if self._context_mode == "custom" and not self._context_filter:
            raise ValueError("context_filter must be provided when context_mode is set to 'custom'.")

    @property
    def agent(self) -> SupportsAgentRun:
        """Get the underlying agent wrapped by this executor."""
        return self._agent

    @property
    def description(self) -> str | None:
        """Get the description of the underlying agent."""
        return self._agent.description

    @handler
    async def run(
        self,
        request: AgentExecutorRequest,
        ctx: WorkflowContext[AgentExecutorResponse, AgentResponse | AgentResponseUpdate],
    ) -> None:
        """Handle an AgentExecutorRequest (canonical input).

        This is the standard path: extend cache with provided messages; if should_respond
        run the agent and emit an AgentExecutorResponse downstream.
        """
        self._cache.extend(request.messages)

        if request.should_respond:
            await self._run_agent_and_emit(ctx)

    @handler
    async def from_response(
        self,
        prior: AgentExecutorResponse,
        ctx: WorkflowContext[AgentExecutorResponse, AgentResponse | AgentResponseUpdate],
    ) -> None:
        """Enable seamless chaining: accept a prior AgentExecutorResponse as input.

        Strategy: treat the prior response's messages as the conversation state and
        immediately run the agent to produce a new response.
        """
        if self._context_mode == "full":
            self._cache.extend(prior.full_conversation)
        elif self._context_mode == "last_agent":
            self._cache.extend(prior.agent_response.messages)
        else:
            if not self._context_filter:
                # This should never happen due to validation in __init__, but mypy doesn't track that well
                raise ValueError("context_filter function must be provided for 'custom' context_mode.")
            self._cache.extend(self._context_filter(prior.full_conversation))

        await self._run_agent_and_emit(ctx)

    @handler
    async def from_str(
        self, text: str, ctx: WorkflowContext[AgentExecutorResponse, AgentResponse | AgentResponseUpdate]
    ) -> None:
        """Accept a raw user prompt string and run the agent.

        The new string input will be added to the cache which is used as the conversation context for the agent run.

        Warning:
            If the upstream executor received an ``AgentExecutorResponse`` but emits a plain
            ``str``, this handler will be invoked instead of ``from_response``. This resets
            the conversation context because only the new string is added to the cache and
            all prior messages from the upstream agent are lost.

            To preserve the full conversation when transforming agent output in a custom
            executor, use ``AgentExecutorResponse.with_text(...)`` so that the message type
            stays ``AgentExecutorResponse`` and ``from_response`` is called instead.
        """
        if not self._cache and ctx.source_executor_ids != [INTERNAL_SOURCE_ID(self.id)]:
            logger.warning(
                "AgentExecutor '%s': from_str handler invoked with an empty cache. "
                "If you are chaining from an AgentExecutor, the upstream custom executor may be "
                "emitting a plain str instead of using AgentExecutorResponse.with_text(...), "
                "which causes the full conversation context to be lost.",
                self.id,
            )
        self._cache.extend(normalize_messages_input(text))
        await self._run_agent_and_emit(ctx)

    @handler
    async def from_message(
        self,
        message: Message,
        ctx: WorkflowContext[AgentExecutorResponse, AgentResponse | AgentResponseUpdate],
    ) -> None:
        """Accept a single Message as input.

        The new message will be added to the cache which is used as the conversation context for the agent run.
        """
        self._cache.extend(normalize_messages_input(message))
        await self._run_agent_and_emit(ctx)

    @handler
    async def from_messages(
        self,
        messages: list[str | Message],
        ctx: WorkflowContext[AgentExecutorResponse, AgentResponse | AgentResponseUpdate],
    ) -> None:
        """Accept a list of chat inputs (strings or Message) as conversation context.

        The new messages will be added to the cache which is used as the conversation context for the agent run.
        """
        self._cache.extend(normalize_messages_input(messages))
        await self._run_agent_and_emit(ctx)

    @response_handler
    async def handle_user_input_response(
        self,
        original_request: Content,
        response: Content,
        ctx: WorkflowContext[AgentExecutorResponse, AgentResponse | AgentResponseUpdate],
    ) -> None:
        """Handle user input responses for approvals and computer calls.

        This will hold the executor's execution until all pending user input requests are resolved.

        Args:
            original_request: The original user-input request sent by the agent.
            response: The application's response to the request.
            ctx: The workflow context for emitting events and outputs.
        """
        if original_request.type == "computer_tool_call":
            _validate_computer_tool_result(original_request, response)
        request_id = original_request.id
        if request_id is None or request_id not in self._pending_agent_requests:
            raise AgentInvalidResponseException("Response must match a pending user input request ID.")
        if response.approved is True and isinstance(response, _WorkflowApprovalResponse):
            from ._agent import WorkflowAgent

            # WorkflowAgent forwards the response to the executor that owns the pending approval.
            if not isinstance(self._agent, WorkflowAgent):
                self._apply_approval_arguments(request_id, original_request, response)
        self._pending_agent_requests.pop(request_id)
        self._queue_pending_response(request_id, response)

        if not self._pending_agent_requests:
            await self._resume_with_pending_responses(ctx)

    def _apply_approval_arguments(
        self, request_id: str, original_request: Content, response: _WorkflowApprovalResponse
    ) -> None:
        pending = _load_pending_approval_requests(self._session)
        request = pending.get(request_id)
        original_call = original_request.function_call
        stored_call = request.function_call if request is not None else None
        edited_call = response.function_call
        edited_arguments = edited_call.parse_arguments() if edited_call is not None else None
        if (
            response.type != "function_approval_response"
            or response.id != request_id
            or request is None
            or _is_hosted_tool_approval(request)
            or stored_call is None
            or original_call is None
            or edited_call is None
            or edited_arguments is None
            or (edited_call.id, edited_call.call_id, edited_call.name)
            != (stored_call.id, stored_call.call_id, stored_call.name)
            or (stored_call.id, stored_call.call_id, stored_call.name, stored_call.parse_arguments())
            != (original_call.id, original_call.call_id, original_call.name, original_call.parse_arguments())
        ):
            raise AgentInvalidResponseException("Edited approval arguments must match the pending local request.")
        stored_call.arguments = copy.deepcopy(edited_arguments)
        _save_pending_approval_requests(self._session, pending)

    def _queue_pending_response(self, request_id: str, response: Content) -> None:
        """Place a reply in request order, including when other replies arrive first."""
        if not self._pending_request_order:
            self._pending_responses_to_agent.append(response)
            return
        if request_id not in self._pending_request_order:
            raise AgentInvalidResponseException("Response request ID is absent from the pending request order.")
        request_index = self._pending_request_order.index(request_id)
        response_index = sum(
            earlier_id not in self._pending_agent_requests for earlier_id in self._pending_request_order[:request_index]
        )
        self._pending_responses_to_agent.insert(response_index, response)

    async def _resume_with_pending_responses(
        self,
        ctx: WorkflowContext[AgentExecutorResponse, AgentResponse | AgentResponseUpdate],
    ) -> None:
        """Resume agent execution after every pending request has reached an outcome."""
        if not self._pending_responses_to_agent:
            return
        cancelled_computer_calls = [
            response
            for response in self._pending_responses_to_agent
            if response.type == "error" and response.additional_properties.get("cancelled_computer_call")
        ]
        messages: list[Message] = []
        for response in self._pending_responses_to_agent:
            role = (
                "tool"
                if response.type in ("function_result", "computer_tool_result")
                else "assistant"
                if response.type == "error"
                else "user"
            )
            if messages and messages[-1].role == role:
                messages[-1].contents.append(response)
            else:
                messages.append(Message(role=role, contents=[response]))
        if cancelled_computer_calls:
            self._pending_responses_to_agent.clear()
            self._pending_request_order.clear()
            self._cache.clear()
            self._full_conversation = [*self._full_conversation, *messages]
            self._session = self._agent.create_session()
            await ctx.yield_output(AgentResponse(messages=messages))
            return
        history_before_run = self._omit_replayed_function_results_from_history()
        self._cache = normalize_messages_input(messages)
        self._pending_responses_to_agent.clear()
        self._pending_request_order.clear()
        completed = False
        try:
            await self._run_agent_and_emit(ctx)
            completed = True
        finally:
            if not completed and history_before_run is not None:
                history_state, original_messages = history_before_run
                history_state["messages"] = original_messages

    def _omit_replayed_function_results_from_history(self) -> tuple[dict[str, Any], list[Message]] | None:
        """Keep staged local results in one ordered replay, not twice in local history."""
        source_id = InMemoryHistoryProvider.DEFAULT_SOURCE_ID
        providers = getattr(self._agent, "context_providers", ())
        if isinstance(providers, Sequence):
            source_id = next(
                (
                    provider.source_id
                    for provider in cast("Sequence[object]", providers)
                    if isinstance(provider, InMemoryHistoryProvider) and provider.load_messages
                ),
                source_id,
            )
        history_state = self._session.state.get(source_id)
        if not isinstance(history_state, dict):
            return None
        history_state = cast("dict[str, Any]", history_state)
        history_raw = history_state.get("messages")
        if not isinstance(history_raw, list):
            return None
        history_items = cast("list[Any]", history_raw)
        if not all(isinstance(message, Message) for message in history_items):
            return None
        history = cast("list[Message]", history_items)
        deferred = [result for result in self._pending_responses_to_agent if result.type == "function_result"]
        if not deferred:
            return None
        start = next(
            (
                index
                for index in range(len(history) - 1, -1, -1)
                if any(
                    content.type == "computer_tool_call" and content.id in self._pending_request_order
                    for content in history[index].contents
                )
            ),
            None,
        )
        if start is None:
            return None
        updated_history = list(history[:start])
        removed = False
        for message in history[start:]:
            kept_contents: list[Content] = []
            for content in message.contents:
                match = next(
                    (
                        index
                        for index, result in enumerate(deferred)
                        if content is result
                        or (
                            content.type == "function_result"
                            and content.id == result.id
                            and content.call_id == result.call_id
                        )
                    ),
                    None,
                )
                if match is None:
                    kept_contents.append(content)
                else:
                    removed = True
                    deferred.pop(match)
            if kept_contents:
                if len(kept_contents) == len(message.contents):
                    updated_history.append(message)
                else:
                    copied_message = copy.copy(message)
                    copied_message.contents = kept_contents
                    updated_history.append(copied_message)
        if not removed:
            return None
        history_state["messages"] = updated_history
        return history_state, history

    @override
    async def _cancel_pending_request(
        self,
        request_id: str,
        ctx: WorkflowContext[AgentExecutorResponse, AgentResponse | AgentResponseUpdate],
    ) -> None:
        """Release an agent-owned user-input request after workflow cancellation."""
        cancelled_request = self._pending_agent_requests.pop(request_id, None)
        if cancelled_request is not None and cancelled_request.type == "function_approval_request":
            self._queue_pending_response(request_id, cancelled_request.to_function_approval_response(approved=False))
        elif (
            cancelled_request is not None
            and cancelled_request.type == "function_call"
            and cancelled_request.call_id is not None
        ):
            cancellation_result = Content.from_function_result(
                call_id=cancelled_request.call_id,
                id=cancelled_request.id,
                result="Error: Tool call was cancelled.",
                additional_properties={"cancelled": True},
            )
            self._queue_pending_response(request_id, cancellation_result)
        elif cancelled_request is not None and cancelled_request.type == "computer_tool_call":
            self._queue_pending_response(
                request_id,
                Content.from_error(
                    message=f"Computer call {cancelled_request.call_id} was cancelled without a result.",
                    additional_properties={"cancelled_computer_call": True},
                ),
            )
        if not self._pending_agent_requests:
            await self._resume_with_pending_responses(ctx)

    @override
    async def on_checkpoint_save(self) -> dict[str, Any]:
        """Capture current executor state for checkpointing.

        NOTE: if the session uses service-side storage, the full session state
        may not be serialized locally.

        Returns:
            A JSON-serializable ``dict`` matching :class:`AgentExecutorCheckpointState`
            (cache, conversation, session, and pending request/response fields).
            The return type remains ``dict[str, Any]`` so subclasses may extend the
            payload and so the override stays compatible with :class:`Executor`.
        """
        return {
            "cache": self._cache,
            "full_conversation": self._full_conversation,
            "agent_session": self._session.to_dict(),
            "pending_agent_requests": self._pending_agent_requests,
            "pending_responses_to_agent": self._pending_responses_to_agent,
            "pending_request_order": self._pending_request_order,
        }

    @override
    async def on_checkpoint_restore(self, state: dict[str, Any]) -> None:
        """Restore executor state from checkpoint.

        Args:
            state: Checkpoint payload matching :class:`AgentExecutorCheckpointState`.
                Missing known keys use empty defaults; unknown keys are ignored.

        Raises:
            WorkflowCheckpointException: If ``state`` is not a mapping or a known
                field has an incompatible type.
        """
        _validate_agent_executor_checkpoint_state(state)

        pending_requests_payload = state.get("pending_agent_requests")
        pending_responses_payload = state.get("pending_responses_to_agent")
        pending_order_payload = state.get("pending_request_order")
        if (
            pending_order_payload is None
            and pending_responses_payload
            and (pending_requests_payload or len(pending_responses_payload) > 1)
        ):
            raise WorkflowCheckpointException(
                "AgentExecutor checkpoint is missing 'pending_request_order' for a partially resolved batch; "
                "restore a checkpoint from before the batch to preserve response order."
            )

        cache_payload = state.get("cache")
        self._cache = cache_payload or []

        full_conversation_payload = state.get("full_conversation")
        self._full_conversation = full_conversation_payload or []

        session_payload = state.get("agent_session")
        if session_payload:
            try:
                self._session = AgentSession.from_dict(session_payload)
            except Exception as exc:
                raise WorkflowCheckpointException(
                    f"AgentExecutor checkpoint field 'agent_session' could not be restored: {exc}"
                ) from exc
        else:
            self._session = self._agent.create_session()

        self._pending_agent_requests = pending_requests_payload or {}

        self._pending_responses_to_agent = pending_responses_payload or []

        self._pending_request_order = (
            pending_order_payload if pending_order_payload is not None else list(self._pending_agent_requests)
        )

    def reset(self) -> None:
        """Reset the internal cache of the executor."""
        logger.debug("AgentExecutor %s: Resetting cache", self.id)
        self._cache.clear()

    async def _run_agent_and_emit(
        self,
        ctx: WorkflowContext[AgentExecutorResponse, AgentResponse | AgentResponseUpdate],
    ) -> None:
        """Execute the underlying agent, emit events, and enqueue response.

        Checks ctx.is_streaming() to determine whether to emit output events (type='output')
        containing incremental updates (streaming mode) or a single output event (type='output')
        containing the complete response (non-streaming mode).
        """
        invocation_messages = self._build_invocation_messages()
        self._session.state[_WORKFLOW_DEFER_COMPUTER_FUNCTION_RESULTS_KEY] = True
        try:
            if ctx.is_streaming():
                # Streaming mode: emit incremental updates
                response = await self._run_agent_streaming(
                    cast(WorkflowContext[Never, AgentResponseUpdate], ctx),
                    messages=invocation_messages,
                )
            else:
                # Non-streaming mode: use run() and emit single event
                response = await self._run_agent(
                    cast(WorkflowContext[Never, AgentResponse], ctx),
                    messages=invocation_messages,
                )
        finally:
            self._session.state.pop(_WORKFLOW_DEFER_COMPUTER_FUNCTION_RESULTS_KEY, None)

        # Snapshot current conversation as cache + latest agent outputs.
        # Do not append to prior snapshots: callers may provide full-history messages
        # in request.messages, and extending would duplicate prior turns.
        self._full_conversation = [*self._cache, *(list(response.messages) if response else [])]

        if response is None:
            # Agent did not complete (e.g., waiting for user input); do not emit response
            logger.info("AgentExecutor %s: Agent did not complete, awaiting user input", self.id)
            return

        agent_response = AgentExecutorResponse(self.id, response, full_conversation=self._full_conversation)
        await ctx.send_message(agent_response)
        self._cache.clear()

    def _build_invocation_messages(self) -> list[Message]:
        """Return an invocation-only copy of the cache with trailing user turn if needed.

        The copy — not ``self._cache`` — is what gets passed to the agent's
        ``run()`` call, so the synthetic "please continue." message never
        persists in the cache or ``full_conversation``. Only the invocation
        that needs the trailing user turn sees it; downstream agents in a
        multi-agent chain are unaffected.
        """
        messages = list(self._cache)
        if self._ensure_trailing_user_turn and messages and messages[-1].role == "assistant":
            logger.debug(
                "AgentExecutor %s: cache ends on an assistant message; appending a synthetic "
                "continuation turn to the invocation-only copy to avoid empty completions from "
                "providers that require a trailing user message.",
                self.id,
            )
            messages.append(Message(role="user", contents=["please continue."]))
        return messages

    async def _run_agent(
        self,
        ctx: WorkflowContext[Never, AgentResponse],
        *,
        messages: list[Message] | None = None,
    ) -> AgentResponse | None:
        """Execute the underlying agent in non-streaming mode.

        Args:
            ctx: The workflow context for emitting events.
            messages: Invocation-only message list. If provided, used instead
                of ``self._cache`` so the synthetic trailing user turn does
                not persist in the cache.

        Returns:
            The complete AgentResponse, or None if waiting for user input.
        """
        raw_run_kwargs = ctx.get_state(WORKFLOW_RUN_KWARGS_KEY, {})
        resolved_run_kwargs = ctx.get_state(RESOLVED_WORKFLOW_RUN_KWARGS_KEY)
        function_invocation_kwargs, client_kwargs = self._prepare_agent_run_args(raw_run_kwargs, resolved_run_kwargs)
        tools = ctx.get_runtime_tools()

        cache = messages if messages is not None else self._cache
        if not cache:
            logger.warning(
                "AgentExecutor %s: Running agent with empty message cache. "
                "This could lead to service error for some LLM providers.",
                self.id,
            )

        run_agent = cast(Callable[..., Awaitable[AgentResponse[Any]]], self._agent.run)
        run_kwargs: dict[str, Any] = {
            "stream": False,
            "session": self._session,
            "function_invocation_kwargs": function_invocation_kwargs,
            "client_kwargs": client_kwargs,
        }
        if tools is not None and self._accepts_runtime_tools:
            run_kwargs["tools"] = tools
        response = await run_agent(cache, **run_kwargs)

        # Handle any user input requests
        if response.user_input_requests:
            user_input_request_count = len(response.user_input_requests)
            total_message_content_count = sum(len(msg.contents) for msg in response.messages)
            if user_input_request_count != total_message_content_count:
                logger.warning(
                    "Response %s contains %d user input requests but total message contents are %d. "
                    "This indicates the response contains both user input requests and message contents. "
                    "Double check if this is the intended behavior, as non user input request contents in "
                    "this response will not be emitted.",
                    response.response_id,
                    user_input_request_count,
                    total_message_content_count,
                )
            await self._register_user_input_requests(response.user_input_requests, ctx, response=response)
            return None

        # Only yield output if the response is complete and not waiting for user input.
        # This is to avoid emitting two events of different types ('output' and 'request_info')
        # that carry the same payload.
        await ctx.yield_output(response)
        return response

    async def _run_agent_streaming(
        self,
        ctx: WorkflowContext[Never, AgentResponseUpdate],
        *,
        messages: list[Message] | None = None,
    ) -> AgentResponse | None:
        """Execute the underlying agent in streaming mode and collect the full response.

        Args:
            ctx: The workflow context for emitting events.
            messages: Invocation-only message list. If provided, used instead
                of ``self._cache`` so the synthetic trailing user turn does
                not persist in the cache.

        Returns:
            The complete AgentResponse, or None if waiting for user input.
        """
        raw_run_kwargs = ctx.get_state(WORKFLOW_RUN_KWARGS_KEY, {})
        resolved_run_kwargs = ctx.get_state(RESOLVED_WORKFLOW_RUN_KWARGS_KEY)
        function_invocation_kwargs, client_kwargs = self._prepare_agent_run_args(raw_run_kwargs, resolved_run_kwargs)
        tools = ctx.get_runtime_tools()

        cache = messages if messages is not None else self._cache
        if not cache:
            logger.warning(
                "AgentExecutor %s: Running agent with empty message cache. "
                "This could lead to service error for some LLM providers.",
                self.id,
            )

        updates: list[AgentResponseUpdate] = []
        deferred_computer_updates: list[tuple[AgentResponseUpdate, int]] = []
        awaiting_computer_finalization = False
        operation_sequence = 0
        active_operation_id: int | None = None
        active_response_id: str | None = None
        active_operation_open = False
        active_continuation_seen = False
        active_terminal_state_emitted = False
        last_operation_id: int | None = None
        last_response_id: str | None = None
        last_continuation_seen = False
        last_terminal_state_emitted = False

        def operation_for_update(update: AgentResponseUpdate) -> int:
            nonlocal operation_sequence, active_operation_id, active_response_id, active_operation_open
            nonlocal active_continuation_seen, active_terminal_state_emitted

            response_id = update.response_id
            if (
                not active_operation_open
                and last_operation_id is not None
                and response_id is None
                and not update.contents
                and update.additional_properties is not None
                and _EVALUATION_TOOLS_METADATA_KEY in update.additional_properties
            ):
                # Agent/RawAgent append this ID-less metadata after provider finalization.
                return last_operation_id

            if (
                active_operation_id is None
                or not active_operation_open
                or (response_id is not None and active_response_id is not None and response_id != active_response_id)
            ):
                operation_sequence += 1
                active_operation_id = operation_sequence
                active_response_id = response_id
                active_continuation_seen = False
                active_terminal_state_emitted = False
            elif response_id is not None and active_response_id is None:
                active_response_id = response_id

            active_operation_open = True
            return active_operation_id

        def operation_for_response(response_id: str | None) -> int | None:
            nonlocal active_response_id

            if response_id is not None:
                if (
                    active_operation_open
                    and active_operation_id is not None
                    and active_response_id in (None, response_id)
                ):
                    active_response_id = response_id
                    return active_operation_id
                if last_operation_id is not None and last_response_id in (None, response_id):
                    return last_operation_id
                return None
            return active_operation_id if active_operation_open else last_operation_id

        def mark_terminal_state_emitted(operation_id: int) -> None:
            nonlocal active_terminal_state_emitted, last_terminal_state_emitted

            if operation_id == active_operation_id:
                active_terminal_state_emitted = True
            elif operation_id == last_operation_id:
                last_terminal_state_emitted = True

        run_agent_stream = cast(Callable[..., ResponseStream[AgentResponseUpdate, AgentResponse[Any]]], self._agent.run)
        run_kwargs: dict[str, Any] = {
            "stream": True,
            "session": self._session,
            "function_invocation_kwargs": function_invocation_kwargs,
            "client_kwargs": client_kwargs,
        }
        if tools is not None and self._accepts_runtime_tools:
            run_kwargs["tools"] = tools
        stream = run_agent_stream(cache, **run_kwargs)
        usage_projector = self._invocation_usage_projector(ctx)
        async for update in stream:
            updates.append(update)
            operation_id = operation_for_update(update)
            operation_state = _get_operation_state(update)
            if update.continuation_token is not None and operation_state != "terminal":
                active_continuation_seen = True
            if any(content.type == "computer_tool_call" and content.user_input_request for content in update.contents):
                awaiting_computer_finalization = True
            if awaiting_computer_finalization:
                deferred_computer_updates.append((update, operation_id))
            elif update.user_input_requests:
                user_input_request_count = len(update.user_input_requests)
                total_message_content_count = len(update.contents)
                if user_input_request_count != total_message_content_count:
                    logger.warning(
                        "Response update %s contains %d user input requests but total message contents are %d. "
                        "This indicates the response update contains both user input requests and message contents. "
                        "Double check if this is the intended behavior, as non user input request contents will "
                        "not be emitted.",
                        update.response_id,
                        user_input_request_count,
                        total_message_content_count,
                    )
            else:
                # Only yield output events for updates that do not contain user input requests.
                # This is to avoid emitting two events of different types ('output' and 'request_info')
                # that carry the same payload.
                await ctx.yield_output(usage_projector.project(update))
                if operation_state == "terminal":
                    active_terminal_state_emitted = True
            if operation_state == "terminal":
                last_operation_id = operation_id
                last_response_id = active_response_id
                last_continuation_seen = active_continuation_seen
                last_terminal_state_emitted = active_terminal_state_emitted
                active_operation_open = False

        # Prefer stream finalization when available so result hooks run
        # (e.g., thread conversation updates). Fall back to reconstructing from updates
        # for compatibility/custom agents that return a plain async iterable.
        # TODO(evmattso): Integrate workflow agent run handling around ResponseStream so
        # AgentExecutor does not need this conditional stream-finalization branch.
        maybe_get_final_response = getattr(stream, "get_final_response", None)
        get_final_response = maybe_get_final_response if callable(maybe_get_final_response) else None
        response: AgentResponse[Any]
        if get_final_response is not None:
            response = await cast(Callable[[], Awaitable[AgentResponse[Any]]], get_final_response)()
        elif is_chat_agent(self._agent):
            response_format = self._agent.default_options.get("response_format")
            response = AgentResponse.from_updates(
                updates,
                output_format_type=response_format,
            )
        else:
            response = AgentResponse.from_updates(updates)

        final_operation_id = operation_for_response(response.response_id)
        completed_computer_calls = {
            (content.id, content.call_id)
            for message in response.messages
            for content in message.contents
            if content.type == "computer_tool_call" and not content.user_input_request
        }
        for update, operation_id in deferred_computer_updates:
            for content in update.contents:
                if content.type == "computer_tool_call" and (content.id, content.call_id) in completed_computer_calls:
                    content.user_input_request = False
                    content.informational_only = True
            output_contents = [content for content in update.contents if not content.user_input_request]
            if output_contents:
                if len(output_contents) == len(update.contents):
                    await ctx.yield_output(usage_projector.project(update))
                else:
                    output_update = copy.copy(update)
                    output_update.contents = output_contents
                    await ctx.yield_output(usage_projector.project(output_update))
                if _get_operation_state(update) == "terminal":
                    mark_terminal_state_emitted(operation_id)
        usage_projector.complete_inner_stream()

        # The finalized response is authoritative: streamed calls can have been
        # satisfied by later output items in the same turn.
        if final_operation_id == active_operation_id:
            final_continuation_seen = active_continuation_seen
            final_terminal_state_emitted = active_terminal_state_emitted
            effective_response_id = active_response_id
        else:
            final_continuation_seen = last_continuation_seen
            final_terminal_state_emitted = last_terminal_state_emitted
            effective_response_id = last_response_id
        if effective_response_id is None:
            effective_response_id = response.response_id
        if (
            _get_operation_state(response) == "terminal"
            and final_operation_id is not None
            and final_continuation_seen
            and not final_terminal_state_emitted
        ):
            # Preserve terminal state without publishing an empty response update.
            terminal_update = AgentResponseUpdate(response_id=effective_response_id)
            _set_operation_state(terminal_update, "terminal")
            with _framework_event_origin():
                await ctx.add_event(WorkflowEvent("intermediate", executor_id=self.id, data=terminal_update))

        if response.user_input_requests:
            await self._register_user_input_requests(response.user_input_requests, ctx, response=response)
            return None

        return response

    def _invocation_usage_projector(self, ctx: WorkflowContext[Any, Any]) -> _CumulativeUsageProjector:
        """Return the usage projector shared by the agent runs of the handler invocation that owns ``ctx``."""
        current = self._invocation_usage
        if current is not None and current[0]() is ctx:
            return current[1]
        projector = _CumulativeUsageProjector()
        self._invocation_usage = (weakref.ref(ctx), projector)
        return projector

    async def _register_user_input_requests(
        self,
        requests: Sequence[Content],
        ctx: WorkflowContext[Any, Any],
        *,
        response: AgentResponse | None = None,
    ) -> None:
        """Validate the full request batch before registering any of its IDs."""
        validated: list[tuple[str, Content]] = []
        seen = set(self._pending_request_order)
        for request in requests:
            request_id = request.id
            if not isinstance(request_id, str) or not request_id:
                raise AgentInvalidResponseException("User input requests must have non-empty IDs.")
            if request_id in seen:
                raise AgentInvalidResponseException(f"Duplicate user input request ID: {request_id}")
            seen.add(request_id)
            validated.append((request_id, request))

        request_ids = {request_id for request_id, _ in validated}
        order: list[str] = [request_id for request_id, _ in validated]
        completed_results: list[Content] = []
        if response is not None and any(request.type == "computer_tool_call" for _, request in validated):
            start = next(
                (
                    index
                    for index, message in enumerate(response.messages)
                    if any(
                        content.type == "computer_tool_call"
                        and content.user_input_request
                        and content.id in request_ids
                        for content in message.contents
                    )
                ),
                None,
            )
            if start is None:
                raise AgentInvalidResponseException("Pending computer call is absent from the final response.")
            contents = [content for message in response.messages[start:] for content in message.contents]
            paired_results = _paired_local_function_results(contents)
            order = []
            for content in contents:
                if content.user_input_request and isinstance(content.id, str) and content.id in request_ids:
                    order.append(content.id)
                elif (
                    content.type == "function_call"
                    and not content.informational_only
                    and content.id
                    and content.call_id
                    and (result := paired_results.get(id(content))) is not None
                ):
                    order.append(content.id)
                    completed_results.append(result)
            if len(order) != len(set(order)) or not request_ids.issubset(order):
                raise AgentInvalidResponseException("Computer batch has missing or duplicate call occurrence IDs.")

        self._pending_request_order.extend(order)
        self._pending_responses_to_agent.extend(completed_results)
        for request_id, request in validated:
            self._pending_agent_requests[request_id] = request
            await ctx.request_info(request, Content, request_id=request_id)

    def _prepare_agent_run_args(
        self,
        raw_run_kwargs: dict[str, Any],
        resolved_run_kwargs: Any = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Prepare function_invocation_kwargs and client_kwargs for agent.run().

        Extracts ``function_invocation_kwargs`` and ``client_kwargs`` from the
        workflow state dict, resolving per-executor entries using ``self.id``. The
        ``__global__`` sentinel key (set by ``Workflow._resolve_invocation_kwargs``) denotes
        global kwargs that apply to all executors. Per-executor dicts use executor IDs as
        keys; this executor extracts only its own entry.

        Returns:
            A 2-tuple of (function_invocation_kwargs, client_kwargs).
        """
        return prepare_agent_run_args(self.id, raw_run_kwargs, resolved_run_kwargs)

    def _resolve_executor_kwargs(self, resolved: dict[str, Any] | None) -> dict[str, Any] | None:
        """Extract this executor's kwargs from a resolved invocation kwargs dict.

        Args:
            resolved: The resolved dict produced by ``Workflow._resolve_invocation_kwargs``,
                containing either a ``__global__`` key (global kwargs) or executor-ID keys
                (per-executor kwargs). May also be ``None``.

        Returns:
            The kwargs for this executor, or ``None`` if not applicable.
        """
        return resolve_executor_kwargs(self.id, resolved)
