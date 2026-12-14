# Copyright (c) Microsoft. All rights reserved.

"""Group chat orchestration primitives.

This module introduces a reusable orchestration surface for orchestrator-directed
multi-agent conversations. The key components are:

- GroupChatRequestMessage / GroupChatResponseMessage: canonical envelopes used
  between the orchestrator and participants.
- GroupChatSelectionFunction: asynchronous callable for pluggable speaker selection logic.
- GroupChatOrchestrator: runtime state machine that delegates to a
  selection function to select the next participant or complete the task.
- GroupChatBuilder: high-level builder that wires orchestrators and participants
  into a workflow graph. It mirrors the ergonomics of SequentialBuilder and
  ConcurrentBuilder while allowing Magentic to reuse the same infrastructure.

The default wiring uses AgentExecutor under the hood for agent participants so
existing observability and streaming semantics continue to apply.
"""

from __future__ import annotations

import inspect
import json
import logging
import sys
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, Literal, cast

from agent_framework import Agent, AgentResponse, AgentResponseUpdate, AgentSession, Message, SupportsAgentRun
from agent_framework._telemetry import mark_feature_used
from agent_framework._workflows._agent_executor import AgentExecutor, AgentExecutorRequest, AgentExecutorResponse
from agent_framework._workflows._agent_utils import prepare_agent_run_args, resolve_agent_id
from agent_framework._workflows._checkpoint import CheckpointStorage
from agent_framework._workflows._const import RESOLVED_WORKFLOW_RUN_KWARGS_KEY, WORKFLOW_RUN_KWARGS_KEY
from agent_framework._workflows._executor import Executor
from agent_framework._workflows._workflow import Workflow
from agent_framework._workflows._workflow_context import WorkflowContext
from pydantic import BaseModel, Field
from typing_extensions import Never

from ._base_group_chat_orchestrator import (
    BaseGroupChatOrchestrator,
    GroupChatParticipantMessage,
    GroupChatRequestMessage,
    GroupChatResponseMessage,
    GroupChatWorkflowContextOutT,
    ParticipantRegistry,
    TerminationCondition,
)
from ._feature_usage import FeatureIndex
from ._orchestration_request_info import AgentApprovalExecutor, validate_request_info_filter
from ._orchestrator_helpers import clean_conversation_for_handoff, extract_markdown_fence_bodies
from ._participant_output_config import (
    UNSET,
    _coalesce_output_from,  # pyright: ignore[reportPrivateUsage]
    _coerce_intermediate_output_from,  # pyright: ignore[reportPrivateUsage]
    _ParticipantIntermediateOutputSelection,  # pyright: ignore[reportPrivateUsage]
    _ParticipantOutputSpecifier,  # pyright: ignore[reportPrivateUsage]
    _resolve_participant_output_config,  # pyright: ignore[reportPrivateUsage]
)
from ._workflow_builder import OrchestrationWorkflowBuilder as WorkflowBuilder

if sys.version_info >= (3, 12):
    from typing import override  # pragma: no cover
else:
    from typing_extensions import override  # pragma: no cover

logger = logging.getLogger(__name__)
DEFAULT_WORKFLOW_NAME = "GroupChat"


@dataclass(frozen=True)
class GroupChatState:
    """Immutable state of the group chat for the selection function to determine the next speaker.

    Attributes:
        current_round: The current round index of the group chat, starting from 0.
        participants: A mapping of participant names to their descriptions in the group chat.
        conversation: The full conversation history up to this point as a list of Message.
    """

    # Round index, starting from 0
    current_round: int
    # participant name to description mapping as a ordered dict
    participants: OrderedDict[str, str]
    # Full conversation history up to this point
    conversation: list[Message]


# region Default orchestrator


# Type alias for the selection function used by the orchestrator to choose the next speaker.
GroupChatSelectionFunction = Callable[[GroupChatState], Awaitable[str] | str]


class GroupChatOrchestrator(BaseGroupChatOrchestrator):
    """Orchestrator that manages a group chat between multiple participants.

    This group chat orchestrator operates under the direction of a selection function
    provided at initialization. The selection function receives the current state of
    the group chat and returns the name of the next participant to speak.

    This orchestrator drives the conversation loop as follows:
    1. Receives initial messages, saves to history, and broadcasts to all participants
    2. Invokes the selection function to determine the next speaker based on the most recent state
    3. Sends a request to the selected participant to generate a response
    4. Receives the participant's response, saves to history, and broadcasts to all participants
       except the one that just spoke
    5. Repeats steps 2-4 until the termination conditions are met

    This is the most basic orchestrator, great for getting started with multi-agent
    conversations. More advanced orchestrators can be built by extending BaseGroupChatOrchestrator
    and implementing custom logic in the message and response handlers.
    """

    def __init__(
        self,
        id: str,
        participant_registry: ParticipantRegistry,
        selection_func: GroupChatSelectionFunction,
        *,
        name: str | None = None,
        max_rounds: int | None = None,
        termination_condition: TerminationCondition | None = None,
    ) -> None:
        """Initialize the GroupChatOrchestrator.

        Args:
            id: Unique executor ID for the orchestrator. The ID must be unique within the workflow.
            participant_registry: Registry of participants in the group chat that track executor types
                (agents vs. executors) and provide resolution utilities.
            selection_func: Function to select the next speaker based on conversation state
            name: Optional display name for the orchestrator in the messages, defaults to executor ID.
                A more descriptive name that is not an ID could help models better understand the role
                of the orchestrator in multi-agent conversations. If the ID is not human-friendly,
                providing a name can improve context for the agents.
            max_rounds: Optional limit on selection rounds to prevent infinite loops.
            termination_condition: Optional callable that halts the conversation when it returns True

        Note: If neither `max_rounds` nor `termination_condition` is provided, the conversation
        will continue indefinitely. It is recommended to always set one of these to ensure proper termination.

        Example:
            Install ``agent-framework-openai`` and set ``OPENAI_API_KEY`` and ``OPENAI_MODEL``
            before running this example.

        .. code-block:: python

            from agent_framework import Agent
            from agent_framework.openai import OpenAIChatClient
            from agent_framework_orchestrations import GroupChatBuilder, GroupChatState


            def round_robin_selector(state: GroupChatState) -> str:
                # Simple round-robin selection among participants
                names = list(state.participants)
                return names[state.current_round % len(names)]


            client = OpenAIChatClient()

            # GroupChatBuilder creates a GroupChatOrchestrator when given a selection_func.
            workflow = GroupChatBuilder(
                participants=[
                    Agent(client=client, name="researcher"),
                    Agent(client=client, name="writer"),
                ],
                selection_func=round_robin_selector,
                orchestrator_name="Coordinator",
                max_rounds=10,
            ).build()
        """
        super().__init__(
            id,
            participant_registry,
            name=name,
            max_rounds=max_rounds,
            termination_condition=termination_condition,
        )
        self._selection_func = selection_func

    @override
    async def _handle_messages(
        self,
        messages: list[Message],
        ctx: WorkflowContext[GroupChatWorkflowContextOutT, list[Message]],
    ) -> None:
        """Initialize orchestrator state and start the conversation loop."""
        self._append_messages(messages)
        # Termination condition will also be applied to the input messages
        if await self._check_terminate_and_yield(
            cast(WorkflowContext[Never, AgentResponse | AgentResponseUpdate], ctx)
        ):
            return

        next_speaker = await self._get_next_speaker()

        # Broadcast messages to all participants for context
        await self._broadcast_messages_to_participants(
            messages,
            cast(WorkflowContext[AgentExecutorRequest | GroupChatParticipantMessage], ctx),
        )
        # Send request to selected participant
        await self._send_request_to_participant(
            next_speaker,
            cast(WorkflowContext[AgentExecutorRequest | GroupChatRequestMessage], ctx),
        )
        self._increment_round()

    @override
    async def _handle_response(
        self,
        response: AgentExecutorResponse | GroupChatResponseMessage,
        ctx: WorkflowContext[GroupChatWorkflowContextOutT, list[Message]],
    ) -> None:
        """Handle a participant response."""
        messages = self._process_participant_response(response)
        # Remove tool-related content to prevent API errors from empty messages
        messages = clean_conversation_for_handoff(messages)
        self._append_messages(messages)

        if await self._check_terminate_and_yield(
            cast(WorkflowContext[Never, AgentResponse | AgentResponseUpdate], ctx)
        ):
            return
        if await self._check_round_limit_and_yield(
            cast(WorkflowContext[Never, AgentResponse | AgentResponseUpdate], ctx)
        ):
            return

        next_speaker = await self._get_next_speaker()

        # Broadcast participant messages to all participants for context, except
        # the participant that just responded
        participant = ctx.get_source_executor_id()
        await self._broadcast_messages_to_participants(
            messages,
            cast(WorkflowContext[AgentExecutorRequest | GroupChatParticipantMessage], ctx),
            participants=[p for p in self._participant_registry.participants if p != participant],
        )
        # Send request to selected participant
        await self._send_request_to_participant(
            next_speaker,
            cast(WorkflowContext[AgentExecutorRequest | GroupChatRequestMessage], ctx),
        )
        self._increment_round()

    async def _get_next_speaker(self) -> str:
        """Determine the next speaker using the selection function."""
        group_chat_state = GroupChatState(
            current_round=self._round_index,
            participants=self._participant_registry.participants,
            conversation=self._get_conversation(),
        )

        next_speaker = self._selection_func(group_chat_state)
        if inspect.isawaitable(next_speaker):
            next_speaker = await next_speaker

        if next_speaker not in self._participant_registry.participants:
            raise RuntimeError(f"Selection function returned unknown participant '{next_speaker}'.")

        return next_speaker


# endregion

# region Agent-based orchestrator


class AgentOrchestrationOutput(BaseModel):
    """Structured output type for the agent in AgentBasedGroupChatOrchestrator."""

    model_config = {
        "extra": "forbid",
        # OpenAI strict mode requires all properties to be in required array
        "json_schema_extra": {"required": ["terminate", "reason", "next_speaker", "final_message"]},
    }

    # Whether to terminate the conversation
    terminate: bool
    # An explanation for the decision made
    reason: str
    # Next speaker to select if not terminating
    next_speaker: str | None = Field(
        default=None,
        description="Name of the next participant to speak (if not terminating)",
    )
    # Optional final message to send if terminating
    final_message: str | None = Field(default=None, description="Optional final message if terminating")


class AgentBasedGroupChatOrchestrator(BaseGroupChatOrchestrator):
    """Orchestrator that manages a group chat between multiple participants.

    This group chat orchestrator is driven by an agent that can select the next speaker
    intelligently based on the conversation context.

    This orchestrator drives the conversation loop as follows:
    1. Receives initial messages, saves to history, and broadcasts to all participants
    2. Invokes the agent to determine the next speaker based on the most recent state
    3. Sends a request to the selected participant to generate a response
    4. Receives the participant's response, saves to history, and broadcasts to all participants
       except the one that just spoke
    5. Repeats steps 2-4 until the termination conditions are met

    Note: The agent will be asked to generate a structured output of type `AgentOrchestrationOutput`,
    thus it must be capable of structured output.
    """

    def __init__(
        self,
        agent: Agent,
        participant_registry: ParticipantRegistry,
        *,
        max_rounds: int | None = None,
        termination_condition: TerminationCondition | None = None,
        retry_attempts: int | None = None,
        session: AgentSession | None = None,
    ) -> None:
        """Initialize the GroupChatOrchestrator.

        Args:
            agent: Agent that selects the next speaker based on conversation state
            participant_registry: Registry of participants in the group chat that track executor types
                (agents vs. executors) and provide resolution utilities.
            max_rounds: Optional limit on selection rounds to prevent infinite loops.
            termination_condition: Optional callable that halts the conversation when it returns True
            retry_attempts: Optional number of retry attempts for the agent in case of failure.
            session: Optional agent session to use for the orchestrator agent.
        """
        super().__init__(
            resolve_agent_id(agent),
            participant_registry,
            name=agent.name,
            max_rounds=max_rounds,
            termination_condition=termination_condition,
        )
        self._agent = agent
        self._retry_attempts = retry_attempts
        self._session = session or agent.create_session()
        # Cache for messages since last agent invocation
        # This is different from the full conversation history maintained by the base orchestrator
        self._cache: list[Message] = []

    @override
    def _append_messages(self, messages: Sequence[Message]) -> None:
        self._cache.extend(messages)
        return super()._append_messages(messages)

    @override
    async def _handle_messages(
        self,
        messages: list[Message],
        ctx: WorkflowContext[GroupChatWorkflowContextOutT, list[Message]],
    ) -> None:
        """Initialize orchestrator state and start the conversation loop."""
        self._append_messages(messages)
        # Termination condition will also be applied to the input messages
        if await self._check_terminate_and_yield(
            cast(WorkflowContext[Never, AgentResponse | AgentResponseUpdate], ctx)
        ):
            return

        agent_orchestration_output = await self._invoke_agent(cast(WorkflowContext[Any, Any], ctx))
        if await self._check_agent_terminate_and_yield(
            agent_orchestration_output,
            cast(WorkflowContext[Never, AgentResponse | AgentResponseUpdate], ctx),
        ):
            return

        # Broadcast messages to all participants for context
        await self._broadcast_messages_to_participants(
            messages,
            cast(WorkflowContext[AgentExecutorRequest | GroupChatParticipantMessage], ctx),
        )
        # Send request to selected participant
        await self._send_request_to_participant(
            # If not terminating, next_speaker must be provided thus will not be None
            agent_orchestration_output.next_speaker,  # type: ignore[arg-type]
            cast(WorkflowContext[AgentExecutorRequest | GroupChatRequestMessage], ctx),
        )
        self._increment_round()

    @override
    async def _handle_response(
        self,
        response: AgentExecutorResponse | GroupChatResponseMessage,
        ctx: WorkflowContext[GroupChatWorkflowContextOutT, list[Message]],
    ) -> None:
        """Handle a participant response."""
        messages = self._process_participant_response(response)
        # Remove tool-related content to prevent API errors from empty messages
        messages = clean_conversation_for_handoff(messages)
        self._append_messages(messages)
        if await self._check_terminate_and_yield(
            cast(WorkflowContext[Never, AgentResponse | AgentResponseUpdate], ctx)
        ):
            return
        if await self._check_round_limit_and_yield(
            cast(WorkflowContext[Never, AgentResponse | AgentResponseUpdate], ctx)
        ):
            return

        agent_orchestration_output = await self._invoke_agent(cast(WorkflowContext[Any, Any], ctx))
        if await self._check_agent_terminate_and_yield(
            agent_orchestration_output,
            cast(WorkflowContext[Never, AgentResponse | AgentResponseUpdate], ctx),
        ):
            return

        # Broadcast participant messages to all participants for context, except
        # the participant that just responded
        participant = ctx.get_source_executor_id()
        await self._broadcast_messages_to_participants(
            messages,
            cast(WorkflowContext[AgentExecutorRequest | GroupChatParticipantMessage], ctx),
            participants=[p for p in self._participant_registry.participants if p != participant],
        )
        # Send request to selected participant
        await self._send_request_to_participant(
            # If not terminating, next_speaker must be provided thus will not be None
            agent_orchestration_output.next_speaker,  # type: ignore[arg-type]
            cast(WorkflowContext[AgentExecutorRequest | GroupChatRequestMessage], ctx),
        )
        self._increment_round()

    @staticmethod
    def _parse_last_json_object(text: str) -> AgentOrchestrationOutput | None:
        """Best-effort parser for concatenated JSON and return the last object.

        Stop-gap workaround:
        In some runs, the orchestrator manager text can contain multiple JSON objects
        concatenated back-to-back (for example: `{...}{...}`), which causes
        `model_validate_json` to fail with trailing characters. Until the root cause
        is fully understood and fixed, decode sequential top-level JSON values and
        validate the last one.
        """
        decoder = json.JSONDecoder()
        index = 0
        parsed: Any | None = None

        while index < len(text):
            while index < len(text) and text[index].isspace():
                index += 1
            if index >= len(text):
                break
            parsed, index = decoder.raw_decode(text, index)

        if parsed is None:
            return None
        return AgentOrchestrationOutput.model_validate(parsed)

    @classmethod
    def _parse_agent_output(cls, agent_response: Any) -> AgentOrchestrationOutput:
        """Parse manager output with defensive fallbacks.

        Preferred path is structured output (`agent_response.value`) when available.
        If only text is available, first attempt strict JSON parsing and then apply a
        temporary concatenated-JSON fallback as a stop-gap. Providers that ignore
        `response_format` often wrap the JSON in a Markdown code fence, so the body of
        the last fenced block is tried as well.
        """
        try:
            structured_value = agent_response.value
        except Exception:
            structured_value = None

        if structured_value is not None:
            return AgentOrchestrationOutput.model_validate(structured_value)

        text_candidates: list[str] = []
        for message in reversed(agent_response.messages):
            if message.role == "assistant" and message.text.strip():
                text_candidates.append(message.text.strip())
                break

        response_text = agent_response.text.strip()
        if response_text and response_text not in text_candidates:
            text_candidates.append(response_text)

        for candidate in list(text_candidates):
            fence_bodies = extract_markdown_fence_bodies(candidate)
            if fence_bodies and fence_bodies[-1] not in text_candidates:
                text_candidates.append(fence_bodies[-1])

        last_error: Exception | None = None
        for candidate in text_candidates:
            try:
                return AgentOrchestrationOutput.model_validate_json(candidate)
            except Exception as ex:
                last_error = ex

            try:
                # Stop-gap fallback for rare cases where multiple JSON objects are
                # returned in one text payload (concatenated with no separator).
                parsed = cls._parse_last_json_object(candidate)
                if parsed is not None:
                    return parsed
            except Exception as ex:
                last_error = ex

        raise ValueError("Failed to parse agent orchestration output.") from last_error

    async def _invoke_agent(self, ctx: WorkflowContext[Any, Any]) -> AgentOrchestrationOutput:
        """Invoke the orchestrator agent to determine the next speaker and termination.

        Args:
            ctx: The workflow context, read for the run kwargs stored by ``Workflow.run``.
                The orchestrator agent runs outside ``AgentExecutor``, so it has to resolve
                those itself or it is the only agent in the group chat that does not see them.
        """
        raw_run_kwargs: dict[str, Any] = ctx.get_state(WORKFLOW_RUN_KWARGS_KEY, {})
        resolved_run_kwargs: Any = ctx.get_state(RESOLVED_WORKFLOW_RUN_KWARGS_KEY)
        function_invocation_kwargs, client_kwargs = prepare_agent_run_args(self.id, raw_run_kwargs, resolved_run_kwargs)

        async def _invoke_agent_helper(conversation: list[Message]) -> AgentOrchestrationOutput:
            # Run the agent in non-streaming mode for simplicity
            agent_response = await self._agent.run(
                messages=conversation,
                session=self._session,
                options={"response_format": AgentOrchestrationOutput},
                function_invocation_kwargs=function_invocation_kwargs,
                client_kwargs=client_kwargs,
            )
            # Parse and validate the structured output
            agent_orchestration_output = self._parse_agent_output(agent_response)

            if not agent_orchestration_output.terminate:
                next_speaker = agent_orchestration_output.next_speaker
                if not next_speaker:
                    raise ValueError("next_speaker must be provided if not terminating the conversation.")
                if next_speaker not in self._participant_registry.participants:
                    raise ValueError(
                        f"Orchestrator agent selected unknown participant '{next_speaker}'. "
                        f"Valid participants: {', '.join(self._participant_registry.participants)}."
                    )

            return agent_orchestration_output

        # We only need the last message for context since history is maintained in the thread
        current_conversation = self._cache.copy()
        self._cache.clear()
        instruction = (
            "Decide what to do next. Respond with a JSON object of the following format:\n"
            "{\n"
            '  "terminate": <true|false>,\n'
            '  "reason": "<explanation for the decision>",\n'
            '  "next_speaker": "<name of the next participant to speak (if not terminating)>",\n'
            '  "final_message": "<optional final message if terminating>"\n'
            "}\n"
            "If not terminating, here are the valid participant names (case-sensitive) and their descriptions:\n"
            + "\n".join([
                f"{name}: {description}" for name, description in self._participant_registry.participants.items()
            ])
        )
        # Prepend instruction as system message
        current_conversation.append(Message(role="user", contents=[instruction]))

        retry_attempts = self._retry_attempts
        while True:
            try:
                return await _invoke_agent_helper(current_conversation)
            except Exception as ex:
                logger.error(f"Agent orchestration invocation failed: {ex}")
                if retry_attempts is None or retry_attempts <= 0:
                    raise
                retry_attempts -= 1
                logger.debug(f"Retrying agent orchestration invocation, attempts left: {retry_attempts}")
                # We don't need the full conversation since the thread should maintain history
                current_conversation = [
                    Message(
                        role="user",
                        contents=[f"Your input could not be parsed due to an error: {ex}. Please try again."],
                    )
                ]

    async def _check_agent_terminate_and_yield(
        self,
        agent_orchestration_output: AgentOrchestrationOutput,
        ctx: WorkflowContext[Never, AgentResponse | AgentResponseUpdate],
    ) -> bool:
        """Yield the orchestrator's completion if termination was requested.

        Args:
            agent_orchestration_output: Output from the orchestrator agent
            ctx: Workflow context for yielding output
        Returns:
            True if termination was requested and output was yielded, False otherwise
        """
        if agent_orchestration_output.terminate:
            final_message = (
                agent_orchestration_output.final_message or "The conversation has been terminated by the agent."
            )
            completion_message = self._create_completion_message(final_message)
            self._append_messages([completion_message])
            await self._yield_completion(ctx, completion_message)
            return True

        return False

    @override
    async def on_checkpoint_save(self) -> dict[str, Any]:
        """Capture current orchestrator state for checkpointing."""
        state = await super().on_checkpoint_save()
        state["cache"] = self._cache
        serialized_session = self._session.to_dict()
        state["session"] = serialized_session

        return state

    @override
    async def on_checkpoint_restore(self, state: dict[str, Any]) -> None:
        """Restore executor state from checkpoint."""
        await super().on_checkpoint_restore(state)
        self._cache = state.get("cache", [])
        serialized_session = state.get("session")
        if serialized_session:
            self._session = AgentSession.from_dict(serialized_session)


# endregion

# region Builder


class GroupChatBuilder:
    r"""High-level builder for group chat workflows.

    GroupChat coordinates multi-agent conversations using an orchestrator that can dynamically
    select participants to speak at each turn based on the conversation state.

    Routing Pattern:
    Agents respond in turns as directed by the orchestrator until termination conditions are met.
    This provides a centralized approach to multi-agent collaboration, similar to a star topology.

    Participants can be a combination of agents and executors. If they are executors, they
    must implement the expected handlers for receiving GroupChat messages and returning responses
    (Read our official documentation for details on implementing custom participant executors).

    The orchestrator can be provided directly, or a simple selection function can be defined
    to choose the next speaker based on the current state. The builder wires everything together
    into a complete workflow graph that can be executed.

    Outputs:
    The final conversation history as a list of Message once the group chat completes.
    """

    DEFAULT_ORCHESTRATOR_ID: ClassVar[str] = "group_chat_orchestrator"

    def __init__(
        self,
        *,
        name: str | None = None,
        participants: Sequence[SupportsAgentRun | Executor] | None = None,
        participant_factories: Sequence[Callable[[], SupportsAgentRun | Executor]] | None = None,
        # Orchestrator config (exactly one required)
        orchestrator_agent: Agent | Callable[[], Agent] | None = None,
        orchestrator: BaseGroupChatOrchestrator | Callable[[], BaseGroupChatOrchestrator] | None = None,
        selection_func: GroupChatSelectionFunction | None = None,
        orchestrator_name: str | None = None,
        # Existing params
        termination_condition: TerminationCondition | None = None,
        max_rounds: int | None = None,
        checkpoint_storage: CheckpointStorage | None = None,
        output_from: Sequence[_ParticipantOutputSpecifier] | Literal["all"] | None = cast(Any, UNSET),
        intermediate_output_from: _ParticipantIntermediateOutputSelection = None,
    ) -> None:
        """Initialize the GroupChatBuilder.

        Args:
            name: Optional workflow identifier. Defaults to ``"GroupChat"``.
            participants: Optional sequence of agent or executor instances for the group chat.
            participant_factories: Optional sequence of callables returning agent or executor instances.
            orchestrator_agent: An instance of Agent or a callable that produces one to manage the group chat.
            orchestrator: An instance of BaseGroupChatOrchestrator or a callable that produces one to manage the
                group chat.
            selection_func: Callable that receives the current GroupChatState and returns the name of the next
                participant to speak.
            orchestrator_name: Optional display name for the orchestrator when using a selection function.
            termination_condition: Optional callable that receives the conversation history and returns
                True to terminate the conversation, False to continue.
            max_rounds: Optional maximum number of orchestrator rounds to prevent infinite conversations.
            checkpoint_storage: Optional checkpoint storage for enabling workflow state persistence.
            output_from: Optional participant names or instances whose ``yield_output`` calls
                surface as workflow ``output`` events alongside the orchestrator. Pass ``"all"`` to select every
                participant.
            intermediate_output_from: Optional participant names or instances whose ``yield_output`` calls
                surface as workflow ``intermediate`` events. Pass ``"all_other"`` to select every participant
                not selected by ``output_from``. Unlisted participant outputs are hidden.
        """
        self._name = name or DEFAULT_WORKFLOW_NAME
        self._participants: dict[str, SupportsAgentRun | Executor] = {}
        self._participant_factories: list[Callable[[], SupportsAgentRun | Executor]] = []

        # Orchestrator related members
        self._orchestrator: BaseGroupChatOrchestrator | None = None
        self._orchestrator_factory: Callable[[], Agent | BaseGroupChatOrchestrator] | None = None
        self._selection_func: GroupChatSelectionFunction | None = None
        self._agent_orchestrator: Agent | None = None
        self._termination_condition: TerminationCondition | None = termination_condition
        self._max_rounds: int | None = max_rounds
        self._orchestrator_name: str | None = None

        # Checkpoint related members
        self._checkpoint_storage: CheckpointStorage | None = checkpoint_storage

        # Request info related members
        self._request_info_enabled: bool = False
        self._request_info_filter: set[str] = set()

        self._output_from = _coalesce_output_from(output_from=output_from)
        self._intermediate_output_from = _coerce_intermediate_output_from(intermediate_output_from)

        if participants is None and participant_factories is None:
            raise ValueError("Either participants or participant_factories must be provided.")

        if participant_factories is not None:
            self._set_participant_factories(participant_factories)
        if participants is not None:
            self._set_participants(participants)

        # Set orchestrator if provided
        if any(x is not None for x in [orchestrator_agent, orchestrator, selection_func]):
            self._set_orchestrator(
                orchestrator_agent=orchestrator_agent,
                orchestrator=orchestrator,
                selection_func=selection_func,
                orchestrator_name=orchestrator_name,
            )

    def _set_orchestrator(
        self,
        *,
        orchestrator_agent: Agent | Callable[[], Agent] | None = None,
        orchestrator: BaseGroupChatOrchestrator | Callable[[], BaseGroupChatOrchestrator] | None = None,
        selection_func: GroupChatSelectionFunction | None = None,
        orchestrator_name: str | None = None,
    ) -> None:
        """Set the orchestrator for this group chat workflow (internal).

        Args:
            orchestrator_agent: An instance of Agent or a callable that produces one to manage the group chat.
            orchestrator: An instance of BaseGroupChatOrchestrator or a callable that produces one to manage the group
                          chat.
            selection_func: Callable that receives the current GroupChatState and returns
                            the name of the next participant to speak, or None to finish.
            orchestrator_name: Optional display name for the orchestrator in the workflow if
                               using a selection function. If not provided, defaults to
                               `GroupChatBuilder.DEFAULT_ORCHESTRATOR_ID`. This parameter is
                               ignored if using an agent or custom orchestrator.

        Raises:
            ValueError: If an orchestrator has already been set or if none or multiple
                        of the parameters are provided.
        """
        if self._agent_orchestrator is not None:
            raise ValueError("An agent orchestrator has already been configured. Set orchestrator config once only.")

        if self._orchestrator is not None:
            raise ValueError("An orchestrator has already been configured. Set orchestrator config once only.")

        if self._orchestrator_factory is not None:
            raise ValueError("A factory has already been configured. Set orchestrator config once only.")

        if self._selection_func is not None:
            raise ValueError("A selection function has already been configured. Set orchestrator config once only.")

        if sum(x is not None for x in [orchestrator_agent, orchestrator, selection_func]) != 1:
            raise ValueError("Exactly one of orchestrator_agent, orchestrator, or selection_func must be provided.")

        if orchestrator_agent is not None and isinstance(orchestrator_agent, Agent):
            self._agent_orchestrator = orchestrator_agent
        elif orchestrator is not None and isinstance(orchestrator, BaseGroupChatOrchestrator):
            self._orchestrator = orchestrator
        elif selection_func is not None:
            self._selection_func = selection_func
            self._orchestrator_name = orchestrator_name
        else:
            self._orchestrator_factory = orchestrator_agent or orchestrator

    def _set_participant_factories(
        self,
        participant_factories: Sequence[Callable[[], SupportsAgentRun | Executor]],
    ) -> None:
        """Set participant factories (internal)."""
        if self._participants:
            raise ValueError("Cannot provide both participants and participant_factories.")

        if self._participant_factories:
            raise ValueError("participant_factories already set.")

        if not participant_factories:
            raise ValueError("participant_factories cannot be empty")

        self._participant_factories = list(participant_factories)

    def _set_participants(self, participants: Sequence[SupportsAgentRun | Executor]) -> None:
        """Set participants (internal)."""
        if self._participant_factories:
            raise ValueError("Cannot provide both participants and participant_factories.")

        if self._participants:
            raise ValueError("participants already set.")

        if not participants:
            raise ValueError("participants cannot be empty.")

        # Name of the executor mapped to participant instance
        named: dict[str, SupportsAgentRun | Executor] = {}
        for participant in participants:
            if isinstance(participant, Executor):
                identifier = participant.id
            elif isinstance(participant, SupportsAgentRun):
                if not participant.name:
                    raise ValueError("SupportsAgentRun participants must have a non-empty name.")
                identifier = participant.name
            else:
                raise TypeError(
                    f"Participants must be SupportsAgentRun or Executor instances. Got {type(participant).__name__}."
                )

            if identifier in named:
                raise ValueError(f"Duplicate participant name '{identifier}' detected")

            named[identifier] = participant

        self._participants = named

    def with_termination_condition(self, termination_condition: TerminationCondition) -> GroupChatBuilder:
        """Set a custom termination condition for the group chat workflow.

        Args:
            termination_condition: Callable that receives the conversation history and returns
                                   True to terminate the conversation, False to continue.

        Returns:
            Self for fluent chaining

        Example:

        .. code-block:: python

            from agent_framework import Message
            from agent_framework_orchestrations import GroupChatBuilder


            def stop_after_two_calls(conversation: list[Message]) -> bool:
                calls = sum(1 for msg in conversation if msg.role == "assistant" and msg.author_name == "specialist")
                return calls >= 2


            specialist_agent = ...
            workflow = (
                GroupChatBuilder(
                    participants=[agent1, specialist_agent],
                    selection_func=my_selection_function,
                )
                .with_termination_condition(stop_after_two_calls)
                .build()
            )
        """
        if self._orchestrator is not None or self._orchestrator_factory is not None:
            logger.warning(
                "Orchestrator has already been configured; setting termination condition on builder has no effect."
            )

        self._termination_condition = termination_condition
        return self

    def with_max_rounds(self, max_rounds: int | None) -> GroupChatBuilder:
        """Set a maximum number of orchestrator rounds to prevent infinite conversations.

        When the round limit is reached, the workflow automatically completes with
        a default completion message. Setting to None allows unlimited rounds.

        Args:
            max_rounds: Maximum number of orchestrator selection rounds, or None for unlimited

        Returns:
            Self for fluent chaining
        """
        if self._orchestrator is not None or self._orchestrator_factory is not None:
            logger.warning("Orchestrator has already been configured; setting max rounds on builder has no effect.")

        self._max_rounds = max_rounds
        return self

    def with_checkpointing(self, checkpoint_storage: CheckpointStorage) -> GroupChatBuilder:
        """Enable checkpointing for the built workflow using the provided storage.

        Checkpointing allows the workflow to persist state and resume from interruption
        points, enabling long-running conversations and failure recovery.

        Args:
            checkpoint_storage: Storage implementation for persisting workflow state

        Returns:
            Self for fluent chaining

        Example:
            Supply two agents, ``agent1`` and ``agent2``, and a speaker selector, ``my_selection_function``.

        .. code-block:: python

            from agent_framework import InMemoryCheckpointStorage
            from agent_framework_orchestrations import GroupChatBuilder

            storage = InMemoryCheckpointStorage()
            workflow = (
                GroupChatBuilder(
                    participants=[agent1, agent2],
                    selection_func=my_selection_function,
                    max_rounds=10,
                )
                .with_checkpointing(storage)
                .build()
            )
        """
        self._checkpoint_storage = checkpoint_storage
        return self

    def with_request_info(self, *, agents: Sequence[str | SupportsAgentRun] | None = None) -> GroupChatBuilder:
        """Enable request info after agent participant responses.

        This enables human-in-the-loop (HIL) scenarios for the group chat orchestration.
        When enabled, the workflow pauses after each agent participant runs, emitting
        a request_info event (type='request_info') that allows the caller to review the conversation and optionally
        inject guidance for the agent participant to iterate. The caller provides input via
        the standard response_handler/request_info pattern.

        Simulated flow with HIL:
        Input -> Orchestrator -> [Participant <-> Request Info] -> Orchestrator -> [Participant <-> Request Info] -> ...

        Note: This is only available for agent participants. Executor participants can incorporate
        request info handling in their own implementation if desired.

        Args:
            agents: Optional list of agents names to enable request info for.
                    If None, enables HIL for all agent participants.

        Returns:
            Self for fluent chaining
        """
        from ._orchestration_request_info import resolve_request_info_filter

        self._request_info_enabled = True
        self._request_info_filter = resolve_request_info_filter(list(agents) if agents else None)

        return self

    def _resolve_orchestrator(self, participants: Sequence[Executor]) -> Executor:
        """Determine the orchestrator to use for the workflow.

        Args:
            participants: List of resolved participant executors
        """
        if all(
            x is None
            for x in [self._agent_orchestrator, self._selection_func, self._orchestrator, self._orchestrator_factory]
        ):
            raise ValueError(
                "No orchestrator has been configured. "
                "Pass orchestrator_agent, orchestrator, or selection_func to the constructor."
            )
        # We don't need to check if multiple are set since that is handled in _set_orchestrator()

        if self._agent_orchestrator:
            return AgentBasedGroupChatOrchestrator(
                agent=self._agent_orchestrator,
                participant_registry=ParticipantRegistry(participants),
                max_rounds=self._max_rounds,
                termination_condition=self._termination_condition,
            )

        if self._selection_func:
            return GroupChatOrchestrator(
                id=self.DEFAULT_ORCHESTRATOR_ID,
                participant_registry=ParticipantRegistry(participants),
                selection_func=self._selection_func,
                name=self._orchestrator_name,
                max_rounds=self._max_rounds,
                termination_condition=self._termination_condition,
            )

        if self._orchestrator:
            return self._orchestrator

        if self._orchestrator_factory:
            orchestrator_instance = self._orchestrator_factory()
            if isinstance(orchestrator_instance, Agent):
                return AgentBasedGroupChatOrchestrator(
                    agent=orchestrator_instance,
                    participant_registry=ParticipantRegistry(participants),
                    max_rounds=self._max_rounds,
                    termination_condition=self._termination_condition,
                )
            if isinstance(orchestrator_instance, BaseGroupChatOrchestrator):
                return orchestrator_instance
            raise TypeError(
                f"Orchestrator factory must return Agent or BaseGroupChatOrchestrator instance. "
                f"Got {type(orchestrator_instance).__name__}."
            )

        # This should never be reached due to the checks above
        raise RuntimeError(
            "Orchestrator could not be resolved. "
            "Pass orchestrator_agent, orchestrator, or selection_func to the constructor."
        )

    def _resolve_participants(self) -> list[Executor]:
        """Resolve participant instances into Executor objects."""
        if not self._participants and not self._participant_factories:
            raise ValueError("No participants provided. Pass participants or participant_factories to the constructor.")
        # We don't need to check if both are set since that is handled in the respective methods

        participants: list[Executor | SupportsAgentRun] = []
        if self._participant_factories:
            for factory in self._participant_factories:
                participant = factory()
                participants.append(participant)
        else:
            participants = list(self._participants.values())

        executors: list[Executor] = []
        for participant in participants:
            if isinstance(participant, Executor):
                executors.append(participant)
            elif isinstance(participant, SupportsAgentRun):
                if self._request_info_enabled and (
                    not self._request_info_filter or resolve_agent_id(participant) in self._request_info_filter
                ):
                    # Handle request info enabled agents
                    executors.append(AgentApprovalExecutor(participant))
                else:
                    executors.append(AgentExecutor(participant))
            else:
                raise TypeError(
                    f"Participants must be SupportsAgentRun or Executor instances. Got {type(participant).__name__}."
                )

        if self._request_info_enabled:
            validate_request_info_filter(
                self._request_info_filter,
                [resolve_agent_id(p) for p in participants if not isinstance(p, Executor)],
            )
        return executors

    def build(self) -> Workflow:
        """Build and validate the group chat workflow.

        Assembles the orchestrator and participants into a complete workflow graph.
        The workflow graph consists of bi-directional edges between the orchestrator and each participant,
        allowing for message exchanges in both directions.

        Returns:
            Validated Workflow instance ready for execution
        """
        mark_feature_used(FeatureIndex.ORCHESTRATION_GROUP_CHAT)
        # Resolve orchestrator and participants to executors
        participants: list[Executor] = self._resolve_participants()
        orchestrator: Executor = self._resolve_orchestrator(participants)

        # Default: only the orchestrator is terminal; participant outputs are hidden
        # unless explicitly designated as terminal or intermediate.
        # `group_chat` orchestrator-progress events keep their dedicated event type.
        designated, intermediate_designated = _resolve_participant_output_config(
            participants=participants,
            output_from=self._output_from,
            intermediate_output_from=self._intermediate_output_from,
            extra_output_executors=[orchestrator],
        )
        workflow_builder = WorkflowBuilder(
            name=self._name,
            start_executor=orchestrator,
            checkpoint_storage=self._checkpoint_storage,
            output_from=designated,
            intermediate_output_from=intermediate_designated,
        )
        for participant in participants:
            # Orchestrator and participant bi-directional edges
            workflow_builder = workflow_builder.add_edge(orchestrator, participant)
            workflow_builder = workflow_builder.add_edge(participant, orchestrator)

        return workflow_builder.build()


# endregion
