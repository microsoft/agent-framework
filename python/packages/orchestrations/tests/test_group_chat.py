# Copyright (c) Microsoft. All rights reserved.

import json
import time
from collections.abc import AsyncIterable, Callable, Sequence
from typing import Any, cast

import pytest
from agent_framework import (
    Agent,
    AgentExecutor,
    AgentExecutorResponse,
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    BaseAgent,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Message,
    WorkflowEvent,
    WorkflowInvocationKwargs,
    WorkflowRunState,
)
from agent_framework._workflows._checkpoint import InMemoryCheckpointStorage
from agent_framework.orchestrations import (
    AgentRequestInfoResponse,
    GroupChatBuilder,
    GroupChatState,
    MagenticContext,
    MagenticManagerBase,
    MagenticProgressLedger,
    MagenticProgressLedgerItem,
)

from agent_framework_orchestrations import AgentBasedGroupChatOrchestrator, BaseGroupChatOrchestrator
from agent_framework_orchestrations._base_group_chat_orchestrator import ParticipantRegistry
from agent_framework_orchestrations._orchestrator_helpers import extract_markdown_fence_bodies


class StubAgent(BaseAgent):
    def __init__(self, agent_name: str, reply_text: str, **kwargs: Any) -> None:
        super().__init__(name=agent_name, description=f"Stub agent {agent_name}", **kwargs)
        self._reply_text = reply_text

    def run(  # type: ignore[override]
        self,
        messages: str | Content | Message | Sequence[str | Content | Message] | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> Any:
        if stream:
            return self._run_stream_impl()
        return self._run_impl()

    async def _run_impl(self) -> AgentResponse[Any]:
        response = Message(role="assistant", contents=[self._reply_text], author_name=self.name)
        return AgentResponse(messages=[response])

    async def _run_stream_impl(self) -> AsyncIterable[AgentResponseUpdate]:
        yield AgentResponseUpdate(
            contents=[Content.from_text(text=self._reply_text)], role="assistant", author_name=self.name
        )


class MockChatClient:
    """Mock chat client that raises NotImplementedError for all methods."""

    additional_properties: dict[str, Any]

    async def get_response(
        self, messages: Any, stream: bool = False, **kwargs: Any
    ) -> ChatResponse | AsyncIterable[ChatResponseUpdate]:
        raise NotImplementedError


class StubManagerAgent(Agent):
    def __init__(self) -> None:
        super().__init__(client=cast(Any, MockChatClient()), name="manager_agent", description="Stub manager")
        self._call_count = 0

    async def run(  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        self,
        messages: str | Content | Message | Sequence[str | Content | Message] | None = None,
        *,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> AgentResponse[Any]:
        if self._call_count == 0:
            self._call_count += 1
            # First call: select the agent (using AgentOrchestrationOutput format)
            payload = {"terminate": False, "reason": "Selecting agent", "next_speaker": "agent", "final_message": None}
            return AgentResponse[Any](
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            (
                                '{"terminate": false, "reason": "Selecting agent", '
                                '"next_speaker": "agent", "final_message": null}'
                            )
                        ],
                        author_name=self.name,
                    )
                ],
                value=payload,
            )

        # Second call: terminate
        payload = {
            "terminate": True,
            "reason": "Task complete",
            "next_speaker": None,
            "final_message": "agent manager final",
        }
        return AgentResponse[Any](
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        (
                            '{"terminate": true, "reason": "Task complete", '
                            '"next_speaker": null, "final_message": "agent manager final"}'
                        )
                    ],
                    author_name=self.name,
                )
            ],
            value=payload,
        )


class ConcatenatedJsonManagerAgent(Agent):
    """Manager agent that emits concatenated JSON in a single assistant message."""

    def __init__(self) -> None:
        super().__init__(
            client=cast(Any, MockChatClient()), name="concat_manager", description="Concatenated JSON manager"
        )
        self._call_count = 0

    async def run(  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        self,
        messages: str | Content | Message | Sequence[str | Content | Message] | None = None,
        *,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> AgentResponse[Any]:
        if self._call_count == 0:
            self._call_count += 1
            return AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            (
                                '{"terminate": false, "reason": "invalid candidate", '
                                '"next_speaker": "unknown", "final_message": null} '
                                '{"terminate": false, "reason": "pick known participant", '
                                '"next_speaker": "agent", "final_message": null}'
                            )
                        ],
                        author_name=self.name,
                    )
                ]
            )

        return AgentResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        (
                            '{"terminate": true, "reason": "Task complete", '
                            '"next_speaker": null, "final_message": "concatenated manager final"}'
                        )
                    ],
                    author_name=self.name,
                )
            ]
        )


class FencedJsonManagerAgent(Agent):
    """Manager agent that ignores response_format and wraps its JSON in a Markdown code fence."""

    def __init__(self) -> None:
        super().__init__(client=cast(Any, MockChatClient()), name="fenced_manager", description="Fenced JSON manager")
        self._call_count = 0

    async def run(  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        self,
        messages: str | Content | Message | Sequence[str | Content | Message] | None = None,
        *,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> AgentResponse[Any]:
        if self._call_count == 0:
            self._call_count += 1
            text = (
                "```json\n"
                '{"terminate": false, "reason": "delegate", "next_speaker": "agent", "final_message": null}\n'
                "```"
            )
        else:
            text = (
                "```json\n"
                "{\n"
                '  "terminate": true,\n'
                '  "reason": "Task complete",\n'
                '  "final_message": "fenced manager final"\n'
                "}\n"
                "```"
            )
        return AgentResponse(messages=[Message(role="assistant", contents=[text], author_name=self.name)])


class ScriptedManagerAgent(Agent):
    """Manager agent that picks the given speakers in order, then terminates."""

    def __init__(self, speakers: list[str]) -> None:
        super().__init__(client=cast(Any, MockChatClient()), name="scripted_manager", description="Scripted manager")
        self._speakers = list(speakers)
        self.received: list[list[Message]] = []

    async def run(  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        self,
        messages: str | Content | Message | Sequence[str | Content | Message] | None = None,
        *,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> AgentResponse[Any]:
        self.received.append(list(cast(list[Message], messages)))
        if self._speakers:
            payload = {"terminate": False, "reason": "delegate", "next_speaker": self._speakers.pop(0)}
        else:
            payload = {"terminate": True, "reason": "done", "next_speaker": None, "final_message": "scripted final"}
        return AgentResponse(
            messages=[Message(role="assistant", contents=[json.dumps(payload)], author_name=self.name)]
        )


def make_sequence_selector() -> Callable[[GroupChatState], str]:
    state_counter = {"value": 0}

    def _selector(state: GroupChatState) -> str:
        participants = list(state.participants.keys())
        step = state_counter["value"]
        state_counter["value"] = step + 1
        if step == 0:
            return participants[0]
        if step == 1 and len(participants) > 1:
            return participants[1]
        # Return first participant to continue (will be limited by max_rounds in tests)
        return participants[0]

    return _selector


class StubMagenticManager(MagenticManagerBase):
    def __init__(self) -> None:
        super().__init__(max_stall_count=3, max_round_count=5)
        self._round = 0

    async def plan(self, magentic_context: MagenticContext) -> Message:
        return Message(role="assistant", contents=["plan"], author_name="magentic_manager")

    async def replan(self, magentic_context: MagenticContext) -> Message:
        return await self.plan(magentic_context)

    async def create_progress_ledger(self, magentic_context: MagenticContext) -> MagenticProgressLedger:
        participants = list(magentic_context.participant_descriptions.keys())
        target = participants[0] if participants else "agent"
        if self._round == 0:
            self._round += 1
            return MagenticProgressLedger(
                is_request_satisfied=MagenticProgressLedgerItem(reason="", answer=False),
                is_in_loop=MagenticProgressLedgerItem(reason="", answer=False),
                is_progress_being_made=MagenticProgressLedgerItem(reason="", answer=True),
                next_speaker=MagenticProgressLedgerItem(reason="", answer=target),
                instruction_or_question=MagenticProgressLedgerItem(reason="", answer="respond"),
            )
        return MagenticProgressLedger(
            is_request_satisfied=MagenticProgressLedgerItem(reason="", answer=True),
            is_in_loop=MagenticProgressLedgerItem(reason="", answer=False),
            is_progress_being_made=MagenticProgressLedgerItem(reason="", answer=True),
            next_speaker=MagenticProgressLedgerItem(reason="", answer=target),
            instruction_or_question=MagenticProgressLedgerItem(reason="", answer=""),
        )

    async def prepare_final_answer(self, magentic_context: MagenticContext) -> Message:
        return Message(role="assistant", contents=["final"], author_name="magentic_manager")


async def test_group_chat_builder_basic_flow() -> None:
    selector = make_sequence_selector()
    alpha = StubAgent("alpha", "ack from alpha")
    beta = StubAgent("beta", "ack from beta")

    workflow = GroupChatBuilder(
        participants=[alpha, beta],
        max_rounds=2,  # Limit rounds to prevent infinite loop
        selection_func=selector,
        orchestrator_name="manager",
    ).build()

    updates: list[AgentResponseUpdate] = []
    async for event in workflow.run("coordinate task", stream=True):
        if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
            updates.append(event.data)

    # Exactly one terminal `output` event = the orchestrator's completion AgentResponseUpdate
    # (mode-aware: streaming yields a single update chunk for the synthesized message).
    assert len(updates) == 1
    # The completion message is authored by the orchestrator.
    assert updates[0].author_name == "manager"


def test_group_chat_builder_uses_stable_default_and_custom_name() -> None:
    participant = StubAgent("agent", "response")

    default_workflow = GroupChatBuilder(
        participants=[participant],
        selection_func=make_sequence_selector(),
    ).build()
    custom_workflow = GroupChatBuilder(
        name="custom-group-chat",
        participants=[participant],
        selection_func=make_sequence_selector(),
    ).build()

    assert default_workflow.name == "GroupChat"
    assert custom_workflow.name == "custom-group-chat"


async def test_group_chat_as_agent_accepts_conversation() -> None:
    selector = make_sequence_selector()
    alpha = StubAgent("alpha", "ack from alpha")
    beta = StubAgent("beta", "ack from beta")

    workflow = GroupChatBuilder(
        participants=[alpha, beta],
        max_rounds=2,  # Limit rounds to prevent infinite loop
        selection_func=selector,
        orchestrator_name="manager",
    ).build()

    agent = workflow.as_agent(name="group-chat-agent")
    conversation = [
        Message(role="user", contents=["kickoff"], author_name="user"),
        Message(role="assistant", contents=["noted"], author_name="alpha"),
    ]
    response = await agent.run(conversation)

    assert response.messages, "Expected agent conversation output"


class KwargsRecordingManagerAgent(StubManagerAgent):
    """Manager agent that records the run kwargs it was invoked with."""

    def __init__(self) -> None:
        super().__init__()
        self.seen_kwargs: list[dict[str, Any]] = []

    async def run(  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        self,
        messages: str | Content | Message | Sequence[str | Content | Message] | None = None,
        *,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> AgentResponse[Any]:
        self.seen_kwargs.append(dict(kwargs))
        return await super().run(messages, session=session, **kwargs)


async def test_agent_manager_receives_workflow_run_kwargs() -> None:
    """The orchestrator agent gets the same run kwargs the participants already get.

    ``workflow.run(function_invocation_kwargs=...)`` is stored in workflow state and
    ``AgentExecutor`` forwards it to every participant agent. The orchestrator agent runs
    outside ``AgentExecutor``, so it has to resolve the same state itself or hosts that put
    request-scoped values there (a user id for tool ACL, say) silently get them on the
    participants and not on the orchestrator.
    """
    manager = KwargsRecordingManagerAgent()
    worker = StubAgent("agent", "worker response")

    workflow = GroupChatBuilder(
        participants=[worker],
        orchestrator_agent=manager,
    ).build()

    async for _ in workflow.run(
        "coordinate task",
        stream=True,
        function_invocation_kwargs={"user_id": "user-123"},
        client_kwargs={"trace_id": "trace-abc"},
    ):
        pass

    assert manager.seen_kwargs, "Expected the orchestrator agent to be invoked"
    for call in manager.seen_kwargs:
        assert call.get("function_invocation_kwargs") == {"user_id": "user-123"}
        assert call.get("client_kwargs") == {"trace_id": "trace-abc"}


async def test_agent_manager_receives_resolved_global_and_specific_run_kwargs() -> None:
    """The #8312 GroupChat path consumes collision-free state through the shared resolver."""
    manager = KwargsRecordingManagerAgent()
    worker = StubAgent("agent", "worker response")
    workflow = GroupChatBuilder(participants=[worker], orchestrator_agent=manager).build()
    invocation_kwargs = WorkflowInvocationKwargs(
        global_kwargs={"shared": "G", "overridden": "global"},
        executor_kwargs={"manager_agent": {"specific": "M", "overridden": "specific"}},
    )

    async for _ in workflow.run(
        "coordinate task",
        stream=True,
        function_invocation_kwargs=invocation_kwargs,
        client_kwargs=invocation_kwargs,
    ):
        pass

    expected = {"shared": "G", "specific": "M", "overridden": "specific"}
    assert manager.seen_kwargs
    for call in manager.seen_kwargs:
        assert call.get("function_invocation_kwargs") == expected
        assert call.get("client_kwargs") == expected


async def test_agent_manager_receives_no_run_kwargs_when_none_supplied() -> None:
    """With nothing declared on the run, the orchestrator is invoked with both kwargs as None.

    This pins the shape rather than just the happy path: the resolution has to return None,
    not an empty dict, so a client that distinguishes the two is not handed a stray {}.
    """
    manager = KwargsRecordingManagerAgent()
    worker = StubAgent("agent", "worker response")

    workflow = GroupChatBuilder(
        participants=[worker],
        orchestrator_agent=manager,
    ).build()

    async for _ in workflow.run("coordinate task", stream=True):
        pass

    assert manager.seen_kwargs, "Expected the orchestrator agent to be invoked"
    for call in manager.seen_kwargs:
        assert call.get("function_invocation_kwargs") is None
        assert call.get("client_kwargs") is None


async def test_agent_manager_handles_concatenated_json_output() -> None:
    manager = ConcatenatedJsonManagerAgent()
    worker = StubAgent("agent", "worker response")

    workflow = GroupChatBuilder(
        participants=[worker],
        orchestrator_agent=manager,
    ).build()

    updates: list[AgentResponseUpdate] = []
    async for event in workflow.run("coordinate task", stream=True):
        if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
            updates.append(event.data)

    assert updates
    final_update = updates[-1]
    # Terminal update is the orchestrator's completion message.
    assert final_update.author_name == manager.name
    assert final_update.text == "concatenated manager final"


async def test_agent_manager_handles_fenced_json_output() -> None:
    manager = FencedJsonManagerAgent()
    worker = StubAgent("agent", "worker response")

    workflow = GroupChatBuilder(
        participants=[worker],
        orchestrator_agent=manager,
    ).build()

    updates: list[AgentResponseUpdate] = []
    async for event in workflow.run("coordinate task", stream=True):
        if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
            updates.append(event.data)

    assert updates
    final_update = updates[-1]
    # terminate=true inside the fence must end the chat, not fall through to max_rounds.
    assert final_update.author_name == manager.name
    assert final_update.text == "fenced manager final"


@pytest.mark.parametrize(
    "text",
    [
        '```json\n{"terminate": true, "reason": "done", "final_message": "bye"}\n```',
        '```\n{"terminate": true, "reason": "done", "final_message": "bye"}\n```',
        '```JSON\r\n{"terminate": true, "reason": "done", "final_message": "bye"}\r\n```',
        '```json {"terminate": true, "reason": "done", "final_message": "bye"} ```',
        'Here is my decision:\n```json\n{"terminate": true, "reason": "done", "final_message": "bye"}\n```',
        '```application/json\n{"terminate": true, "reason": "done", "final_message": "bye"}\n```',
        '``` json\n{"terminate": true, "reason": "done", "final_message": "bye"}\n```',
        '```{"terminate": true, "reason": "done", "final_message": "bye"}```',
        '````json\n{"terminate": true, "reason": "done", "final_message": "bye"}\n````',
        (
            'Draft:\n```json\n{"terminate": false, "reason": "draft"}\n```\n'
            'Final:\n```json\n{"terminate": true, "reason": "done", "final_message": "bye"}\n```'
        ),
    ],
)
def test_agent_orchestrator_parses_fenced_json(text: str) -> None:
    response = AgentResponse(messages=[Message(role="assistant", contents=[text])])

    output = AgentBasedGroupChatOrchestrator._parse_agent_output(response)

    assert output.terminate is True
    assert output.final_message == "bye"


def test_agent_orchestrator_parses_fenced_json_with_nested_fence_in_final_message() -> None:
    final_message = "Run this:\n```python\nprint('hi')\n```\nDone."
    payload = json.dumps({"terminate": True, "reason": "done", "final_message": final_message}, indent=2)
    response = AgentResponse(messages=[Message(role="assistant", contents=[f"```json\n{payload}\n```"])])

    output = AgentBasedGroupChatOrchestrator._parse_agent_output(response)

    assert output.terminate is True
    assert output.final_message == final_message


def test_agent_orchestrator_rejects_unterminated_fence_in_linear_time() -> None:
    # A backtracking extractor stalled for seconds on an unterminated fence followed by
    # whitespace, and this parser runs on the event loop.
    text = "```json\n" + " " * 200_000 + "\n" + "\t" * 200_000
    response = AgentResponse(messages=[Message(role="assistant", contents=[text])])

    started = time.perf_counter()
    with pytest.raises(ValueError, match="Failed to parse agent orchestration output"):
        AgentBasedGroupChatOrchestrator._parse_agent_output(response)
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("no fences here", []),
        ("```json\n{}\n```", ["{}"]),
        ("```\nfirst\n```\ntext\n```py\nsecond\n```", ["first", "second"]),
        ("````md\nouter\n```py\ninner\n```\n````", ["outer\n```py\ninner\n```"]),
        ('```json\n{"a": "x ``` y"}\n```', ['{"a": "x ``` y"}']),
        ("```json\n{}", []),
        ("```\n```", []),
    ],
)
def test_extract_markdown_fence_bodies(text: str, expected: list[str]) -> None:
    assert extract_markdown_fence_bodies(text) == expected


def test_agent_orchestrator_rejects_fenced_non_json() -> None:
    response = AgentResponse(messages=[Message(role="assistant", contents=["```json\nnot json\n```"])])

    with pytest.raises(ValueError, match="Failed to parse agent orchestration output"):
        AgentBasedGroupChatOrchestrator._parse_agent_output(response)


# Comprehensive tests for group chat functionality


class TestGroupChatBuilder:
    """Tests for GroupChatBuilder validation and configuration."""

    def test_build_without_manager_raises_error(self) -> None:
        """Test that building without a manager raises ValueError."""
        agent = StubAgent("test", "response")

        builder = GroupChatBuilder(participants=[agent])

        with pytest.raises(
            ValueError,
            match=r"No orchestrator has been configured\.",
        ):
            builder.build()

    def test_build_without_participants_raises_error(self) -> None:
        """Test that constructing with empty participants raises ValueError."""
        with pytest.raises(ValueError):
            GroupChatBuilder(participants=[])

    def test_duplicate_manager_configuration_raises_error(self) -> None:
        """Test that configuring multiple orchestrator options raises ValueError."""
        agent = StubAgent("test", "response")

        def selector(state: GroupChatState) -> str:
            return "agent"

        with pytest.raises(
            ValueError,
            match=r"Exactly one of",
        ):
            GroupChatBuilder(participants=[agent], selection_func=selector, orchestrator_agent=StubManagerAgent())

    def test_empty_participants_raises_error(self) -> None:
        """Test that empty participants list raises ValueError."""
        with pytest.raises(ValueError, match="participants cannot be empty"):
            GroupChatBuilder(participants=[])

    def test_duplicate_participant_names_raises_error(self) -> None:
        """Test that duplicate participant names raise ValueError."""
        agent1 = StubAgent("test", "response1")
        agent2 = StubAgent("test", "response2")

        with pytest.raises(ValueError, match="Duplicate participant name 'test'"):
            GroupChatBuilder(participants=[agent1, agent2])

    def test_agent_without_name_raises_error(self) -> None:
        """Test that agent without name attribute raises ValueError."""

        class AgentWithoutName(BaseAgent):
            def __init__(self) -> None:
                super().__init__(name="", description="test")

            def run(self, messages: Any = None, *, stream: bool = False, session: Any = None, **kwargs: Any) -> Any:
                if stream:

                    async def _stream() -> AsyncIterable[AgentResponseUpdate]:
                        yield AgentResponseUpdate(contents=[])

                    return _stream()
                return self._run_impl()

            async def _run_impl(self) -> AgentResponse[Any]:
                return AgentResponse(messages=[])

        agent = AgentWithoutName()

        with pytest.raises(ValueError, match="SupportsAgentRun participants must have a non-empty name"):
            GroupChatBuilder(participants=[agent])

    def test_empty_participant_name_raises_error(self) -> None:
        """Test that empty participant name raises ValueError."""
        agent = StubAgent("", "response")  # Agent with empty name

        with pytest.raises(ValueError, match="SupportsAgentRun participants must have a non-empty name"):
            GroupChatBuilder(participants=[agent])


class TestGroupChatWorkflow:
    """Tests for GroupChat workflow functionality."""

    async def test_max_rounds_enforcement(self) -> None:
        """Test that max_rounds properly limits conversation rounds."""
        call_count = {"value": 0}

        def selector(state: GroupChatState) -> str:
            call_count["value"] += 1
            # Always return the agent name to try to continue indefinitely
            return "agent"

        agent = StubAgent("agent", "response")

        workflow = GroupChatBuilder(
            participants=[agent],
            max_rounds=2,  # Limit to 2 rounds
            selection_func=selector,
        ).build()

        assert workflow.name == "GroupChat"
        updates: list[AgentResponseUpdate] = []
        async for event in workflow.run("test task", stream=True):
            if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
                updates.append(event.data)

        # Exactly one terminal output event = orchestrator's max-rounds completion update.
        assert len(updates) == 1
        assert "maximum number of rounds" in (updates[0].text or "").lower()

    async def test_termination_condition_halts_conversation(self) -> None:
        """Test that a custom termination condition stops the workflow."""

        def selector(state: GroupChatState) -> str:
            return "agent"

        def termination_condition(conversation: list[Message]) -> bool:
            replies = [msg for msg in conversation if msg.role == "assistant" and msg.author_name == "agent"]
            return len(replies) >= 2

        agent = StubAgent("agent", "response")

        workflow = GroupChatBuilder(
            participants=[agent],
            termination_condition=termination_condition,
            selection_func=selector,
        ).build()

        updates: list[AgentResponseUpdate] = []
        async for event in workflow.run("test task", stream=True):
            if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
                updates.append(event.data)

        assert updates, "Expected termination to yield output"
        # Terminal update is the orchestrator's completion message only.
        assert "termination condition" in (updates[-1].text or "").lower()

    async def test_termination_yields_update_in_streaming(self) -> None:
        """In streaming mode, the orchestrator's terminal completion surfaces as `AgentResponseUpdate`.

        Mirrors AgentExecutor's mode-aware behavior: streaming workflows produce per-chunk
        `AgentResponseUpdate` events; the synthesized termination message is logically a
        single chunk, so it should be a single `AgentResponseUpdate`.
        """

        def selector(state: GroupChatState) -> str:
            return "agent"

        def termination_condition(conversation: list[Message]) -> bool:
            replies = [msg for msg in conversation if msg.role == "assistant" and msg.author_name == "agent"]
            return len(replies) >= 2

        workflow = GroupChatBuilder(
            participants=[StubAgent("agent", "response")],
            termination_condition=termination_condition,
            selection_func=selector,
        ).build()

        terminal: AgentResponseUpdate | None = None
        async for event in workflow.run("test task", stream=True):
            if event.type == "output":
                terminal = event.data  # last output event wins

        assert isinstance(terminal, AgentResponseUpdate), (
            f"Expected AgentResponseUpdate in streaming mode, got {type(terminal).__name__}"
        )
        assert "termination condition" in (terminal.text or "").lower()

    async def test_termination_yields_response_in_non_streaming(self) -> None:
        """In non-streaming mode, the orchestrator's terminal completion surfaces as `AgentResponse`."""

        def selector(state: GroupChatState) -> str:
            return "agent"

        def termination_condition(conversation: list[Message]) -> bool:
            replies = [msg for msg in conversation if msg.role == "assistant" and msg.author_name == "agent"]
            return len(replies) >= 2

        workflow = GroupChatBuilder(
            participants=[StubAgent("agent", "response")],
            termination_condition=termination_condition,
            selection_func=selector,
        ).build()

        events = await workflow.run("test task")
        outputs = [ev for ev in events if ev.type == "output"]
        assert len(outputs) == 1
        assert isinstance(outputs[0].data, AgentResponse)
        assert "termination condition" in outputs[0].data.messages[-1].text.lower()

    async def test_max_rounds_yields_update_in_streaming(self) -> None:
        """Max-rounds completion in streaming mode surfaces as `AgentResponseUpdate`."""

        def selector(state: GroupChatState) -> str:
            return "agent"

        workflow = GroupChatBuilder(
            participants=[StubAgent("agent", "response")],
            max_rounds=2,
            selection_func=selector,
        ).build()

        terminal: AgentResponseUpdate | None = None
        async for event in workflow.run("test task", stream=True):
            if event.type == "output":
                terminal = event.data

        assert isinstance(terminal, AgentResponseUpdate), (
            f"Expected AgentResponseUpdate in streaming mode, got {type(terminal).__name__}"
        )
        assert "maximum number of rounds" in (terminal.text or "").lower()

    async def test_termination_condition_agent_manager_finalizes(self) -> None:
        """Test that termination condition with agent orchestrator produces default termination message."""
        manager = StubManagerAgent()
        worker = StubAgent("agent", "response")

        workflow = GroupChatBuilder(
            participants=[worker],
            termination_condition=lambda conv: any(msg.author_name == "agent" for msg in conv),
            orchestrator_agent=manager,
        ).build()

        updates: list[AgentResponseUpdate] = []
        async for event in workflow.run("test task", stream=True):
            if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
                updates.append(event.data)

        assert updates, "Expected termination to yield output"
        final_update = updates[-1]
        assert final_update.text == BaseGroupChatOrchestrator.TERMINATION_CONDITION_MET_MESSAGE
        assert final_update.author_name == manager.name

    async def test_unknown_participant_error(self) -> None:
        """Test that unknown participant selection raises error."""

        def selector(state: GroupChatState) -> str:
            return "unknown_agent"  # Return non-existent participant

        agent = StubAgent("agent", "response")

        workflow = GroupChatBuilder(participants=[agent], selection_func=selector).build()

        with pytest.raises(RuntimeError, match="Selection function returned unknown participant 'unknown_agent'"):
            async for _ in workflow.run("test task", stream=True):
                pass

    async def test_agent_manager_unknown_participant_error(self) -> None:
        """Test that a manager agent picking an unknown participant raises instead of stalling."""
        writer = StubAgent("writer", "draft")
        manager = ScriptedManagerAgent(["Writer"])

        workflow = GroupChatBuilder(participants=[writer], orchestrator_agent=manager).build()

        with pytest.raises(ValueError, match="unknown participant 'Writer'"):
            await workflow.run("test task")

    async def test_agent_manager_retries_after_unknown_participant(self) -> None:
        """Test that an unknown participant pick counts as a failed attempt and is retried."""
        writer = StubAgent("writer", "draft")
        manager = ScriptedManagerAgent(["Writer", "writer"])
        orchestrator = AgentBasedGroupChatOrchestrator(
            agent=manager,
            participant_registry=ParticipantRegistry([AgentExecutor(writer)]),
            retry_attempts=1,
        )

        workflow = GroupChatBuilder(participants=[writer], orchestrator=orchestrator).build()
        result = await workflow.run("test task")

        outputs = result.get_outputs()
        assert len(outputs) == 1
        assert outputs[0].text == "scripted final"
        # The retry prompt tells the manager which name was wrong.
        assert "unknown participant 'Writer'" in manager.received[1][0].text
        # The corrected pick reached the participant before the manager terminated.
        assert any(m.author_name == "writer" and m.text == "draft" for m in manager.received[2])


class TestCheckpointing:
    """Tests for checkpointing functionality."""

    async def test_workflow_with_checkpointing(self) -> None:
        """Test that workflow works with checkpointing enabled."""

        def selector(state: GroupChatState) -> str:
            return "agent"

        agent = StubAgent("agent", "response")
        storage = InMemoryCheckpointStorage()

        workflow = GroupChatBuilder(
            participants=[agent],
            max_rounds=1,
            checkpoint_storage=storage,
            selection_func=selector,
        ).build()
        assert workflow.name == "GroupChat"

        updates: list[AgentResponseUpdate] = []
        async for event in workflow.run("test task", stream=True):
            if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
                updates.append(event.data)

        assert len(updates) == 1  # Should complete normally


class TestConversationHandling:
    """Tests for different conversation input types."""

    async def test_handle_empty_conversation_raises_error(self) -> None:
        """Test that empty conversation list raises ValueError."""

        def selector(state: GroupChatState) -> str:
            return "agent"

        agent = StubAgent("agent", "response")

        workflow = GroupChatBuilder(participants=[agent], max_rounds=1, selection_func=selector).build()

        with pytest.raises(ValueError, match="At least one Message is required to start the group chat workflow."):
            async for _ in workflow.run([], stream=True):
                pass

    async def test_handle_string_input(self) -> None:
        """Test handling string input creates proper Message."""

        def selector(state: GroupChatState) -> str:
            # Verify the conversation has the user message
            assert len(state.conversation) > 0
            assert state.conversation[0].role == "user"
            assert state.conversation[0].text == "test string"
            return "agent"

        agent = StubAgent("agent", "response")

        workflow = GroupChatBuilder(participants=[agent], max_rounds=1, selection_func=selector).build()

        updates: list[AgentResponseUpdate] = []
        async for event in workflow.run("test string", stream=True):
            if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
                updates.append(event.data)

        assert len(updates) == 1

    async def test_handle_chat_message_input(self) -> None:
        """Test handling Message input directly."""
        task_message = Message(role="user", contents=["test message"])

        def selector(state: GroupChatState) -> str:
            # Verify the task message was preserved in conversation
            assert len(state.conversation) > 0
            assert state.conversation[0] == task_message
            return "agent"

        agent = StubAgent("agent", "response")

        workflow = GroupChatBuilder(participants=[agent], max_rounds=1, selection_func=selector).build()

        updates: list[AgentResponseUpdate] = []
        async for event in workflow.run(task_message, stream=True):
            if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
                updates.append(event.data)

        assert len(updates) == 1

    async def test_handle_conversation_list_input(self) -> None:
        """Test handling conversation list preserves context."""
        conversation = [
            Message(role="system", contents=["system message"]),
            Message(role="user", contents=["user message"]),
        ]

        def selector(state: GroupChatState) -> str:
            # Verify conversation context is preserved
            assert len(state.conversation) >= 2
            assert state.conversation[-1].text == "user message"
            return "agent"

        agent = StubAgent("agent", "response")

        workflow = GroupChatBuilder(participants=[agent], max_rounds=1, selection_func=selector).build()

        updates: list[AgentResponseUpdate] = []
        async for event in workflow.run(conversation, stream=True):
            if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
                updates.append(event.data)

        assert len(updates) == 1


class TestRoundLimitEnforcement:
    """Tests for round limit checking functionality."""

    async def test_round_limit_in_apply_directive(self) -> None:
        """Test round limit enforcement."""
        rounds_called = {"count": 0}

        def selector(state: GroupChatState) -> str:
            rounds_called["count"] += 1
            # Keep trying to select agent to test limit enforcement
            return "agent"

        agent = StubAgent("agent", "response")

        workflow = GroupChatBuilder(
            participants=[agent],
            max_rounds=1,  # Very low limit
            selection_func=selector,
        ).build()

        updates: list[AgentResponseUpdate] = []
        async for event in workflow.run("test", stream=True):
            if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
                updates.append(event.data)

        # Exactly one terminal output event = orchestrator's max-rounds completion update.
        assert len(updates) == 1
        assert "maximum number of rounds" in (updates[0].text or "").lower()

    async def test_round_limit_in_ingest_participant_message(self) -> None:
        """Test round limit enforcement after participant response."""
        responses_received = {"count": 0}

        def selector(state: GroupChatState) -> str:
            responses_received["count"] += 1
            if responses_received["count"] == 1:
                return "agent"  # First call selects agent
            return "agent"  # Try to continue, but should hit limit

        agent = StubAgent("agent", "response from agent")

        workflow = GroupChatBuilder(
            participants=[agent],
            max_rounds=1,  # Hit limit after first response
            selection_func=selector,
        ).build()

        updates: list[AgentResponseUpdate] = []
        async for event in workflow.run("test", stream=True):
            if event.type == "output" and isinstance(event.data, AgentResponseUpdate):
                updates.append(event.data)

        # Exactly one terminal output event = orchestrator's max-rounds completion update.
        assert len(updates) == 1
        assert "maximum number of rounds" in (updates[0].text or "").lower()


async def test_group_chat_checkpoint_runtime_only() -> None:
    """Test checkpointing configured ONLY at runtime, not at build time."""
    storage = InMemoryCheckpointStorage()

    agent_a = StubAgent("agentA", "Reply from A")
    agent_b = StubAgent("agentB", "Reply from B")
    selector = make_sequence_selector()

    wf = GroupChatBuilder(participants=[agent_a, agent_b], max_rounds=2, selection_func=selector).build()

    baseline_update: AgentResponseUpdate | None = None
    async for ev in wf.run("runtime checkpoint test", checkpoint_storage=storage, stream=True):
        if ev.type == "output" and isinstance(ev.data, AgentResponseUpdate):
            baseline_update = ev.data
        if ev.type == "status" and ev.state in (
            WorkflowRunState.IDLE,
            WorkflowRunState.IDLE_WITH_PENDING_REQUESTS,
        ):
            break

    assert baseline_update is not None

    checkpoints = await storage.list_checkpoints(workflow_name=wf.name)
    assert len(checkpoints) > 0, "Runtime-only checkpointing should have created checkpoints"


async def test_group_chat_checkpoint_runtime_overrides_buildtime() -> None:
    """Test that runtime checkpoint storage overrides build-time configuration."""
    import tempfile

    with tempfile.TemporaryDirectory() as temp_dir1, tempfile.TemporaryDirectory() as temp_dir2:
        from agent_framework._workflows._checkpoint import FileCheckpointStorage

        buildtime_storage = FileCheckpointStorage(temp_dir1)
        runtime_storage = FileCheckpointStorage(temp_dir2)

        agent_a = StubAgent("agentA", "Reply from A")
        agent_b = StubAgent("agentB", "Reply from B")
        selector = make_sequence_selector()

        wf = GroupChatBuilder(
            participants=[agent_a, agent_b],
            max_rounds=2,
            checkpoint_storage=buildtime_storage,
            selection_func=selector,
        ).build()
        baseline_update: AgentResponseUpdate | None = None
        async for ev in wf.run("override test", checkpoint_storage=runtime_storage, stream=True):
            if ev.type == "output" and isinstance(ev.data, AgentResponseUpdate):
                baseline_update = ev.data
            if ev.type == "status" and ev.state in (
                WorkflowRunState.IDLE,
                WorkflowRunState.IDLE_WITH_PENDING_REQUESTS,
            ):
                break

        assert baseline_update is not None

        buildtime_checkpoints = await buildtime_storage.list_checkpoints(workflow_name=wf.name)
        runtime_checkpoints = await runtime_storage.list_checkpoints(workflow_name=wf.name)

        assert len(runtime_checkpoints) > 0, "Runtime storage should have checkpoints"
        assert len(buildtime_checkpoints) == 0, "Build-time storage should have no checkpoints when overridden"


async def test_group_chat_with_request_info_filtering():
    """Test that with_request_info(agents=[...]) only pauses before specified agents run."""
    # Create agents - we want to verify only beta triggers pause
    alpha = StubAgent("alpha", "response from alpha")
    beta = StubAgent("beta", "response from beta")

    # Manager that selects alpha first, then beta, then finishes
    call_count = 0

    async def selector(state: GroupChatState) -> str:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return "alpha"
        if call_count == 2:
            return "beta"
        # Return to alpha to continue
        return "alpha"

    workflow = (
        GroupChatBuilder(
            participants=[alpha, beta],
            max_rounds=2,
            selection_func=selector,
            orchestrator_name="manager",
        )
        .with_request_info(agents=["beta"])  # Only pause before beta runs
        .build()
    )

    # Run until we get a request info event (should be before beta, not alpha)
    request_events: list[WorkflowEvent] = []
    async for event in workflow.run("test task", stream=True):
        if event.type == "request_info" and isinstance(event.data, AgentExecutorResponse):
            request_events.append(event)
            # Don't break - let stream complete naturally when paused

    # Should have exactly one request event before beta
    assert len(request_events) == 1
    request_event = request_events[0]

    # The target agent should be beta's executor ID
    assert isinstance(request_event.data, AgentExecutorResponse)
    assert request_event.source_executor_id == "beta"

    # Continue the workflow with a response
    outputs: list[WorkflowEvent] = []
    async for event in workflow.run(
        stream=True, responses={request_event.request_id: AgentRequestInfoResponse.approve()}
    ):
        if event.type == "output":
            outputs.append(event)

    # Workflow should complete
    assert len(outputs) == 1


async def test_group_chat_with_request_info_no_filter_pauses_all():
    """Test that with_request_info() without agents pauses before all participants."""
    # Create agents
    alpha = StubAgent("alpha", "response from alpha")

    # Manager selects alpha then finishes
    call_count = 0

    async def selector(state: GroupChatState) -> str:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return "alpha"
        # Keep returning alpha to continue
        return "alpha"

    workflow = (
        GroupChatBuilder(
            participants=[alpha],
            max_rounds=1,
            selection_func=selector,
            orchestrator_name="manager",
        )
        .with_request_info()  # No filter - pause for all
        .build()
    )

    # Run until we get a request info event
    request_events: list[WorkflowEvent] = []
    async for event in workflow.run("test task", stream=True):
        if event.type == "request_info" and isinstance(event.data, AgentExecutorResponse):
            request_events.append(event)
            break

    # Should pause before alpha
    assert len(request_events) == 1
    assert request_events[0].source_executor_id == "alpha"


def test_group_chat_builder_with_request_info_returns_self():
    """Test that with_request_info() returns self for method chaining."""
    agent = StubAgent("test", "response")
    builder = GroupChatBuilder(participants=[agent])
    result = builder.with_request_info()
    assert result is builder

    # Also test with agents parameter
    builder2 = GroupChatBuilder(participants=[agent])
    result2 = builder2.with_request_info(agents=["test"])
    assert result2 is builder2


# region Orchestrator Factory Tests


def test_group_chat_builder_rejects_multiple_orchestrator_configurations():
    """Test that configuring multiple orchestrators raises ValueError."""

    def selector(state: GroupChatState) -> str:
        return list(state.participants.keys())[0]

    def agent_factory() -> Agent:
        return cast(Agent, StubManagerAgent())

    agent = StubAgent("test", "response")

    # Both selection_func and orchestrator_agent provided simultaneously - should fail
    with pytest.raises(ValueError, match=r"Exactly one of"):
        GroupChatBuilder(participants=[agent], selection_func=selector, orchestrator_agent=StubManagerAgent())

    # Test with agent_factory - already has factory, should fail with second config
    with pytest.raises(ValueError, match=r"Exactly one of"):
        GroupChatBuilder(participants=[agent], orchestrator_agent=agent_factory, selection_func=selector)


def test_group_chat_builder_requires_exactly_one_orchestrator_option():
    """Test that exactly one orchestrator option must be provided."""

    def selector(state: GroupChatState) -> str:
        return list(state.participants.keys())[0]

    def agent_factory() -> Agent:
        return cast(Agent, StubManagerAgent())

    agent = StubAgent("test", "response")

    # No orchestrator options provided - only fails at build() time
    with pytest.raises(ValueError, match="No orchestrator has been configured"):
        GroupChatBuilder(participants=[agent]).build()

    # Multiple options provided
    with pytest.raises(ValueError, match="Exactly one of"):
        GroupChatBuilder(participants=[agent], selection_func=selector, orchestrator_agent=agent_factory)


async def test_group_chat_with_orchestrator_factory_returning_chat_agent():
    """Test workflow creation using orchestrator_factory that returns Agent."""
    factory_call_count = 0

    class DynamicManagerAgent(Agent):
        """Manager agent that dynamically selects from available participants."""

        def __init__(self) -> None:
            super().__init__(client=cast(Any, MockChatClient()), name="dynamic_manager", description="Dynamic manager")
            self._call_count = 0

        async def run(  # type: ignore[override]  # ty: ignore[incompatible-method-override]
            self,
            messages: str | Content | Message | Sequence[str | Content | Message] | None = None,
            *,
            session: AgentSession | None = None,
            **kwargs: Any,
        ) -> AgentResponse[Any]:
            if self._call_count == 0:
                self._call_count += 1
                payload = {
                    "terminate": False,
                    "reason": "Selecting alpha",
                    "next_speaker": "alpha",
                    "final_message": None,
                }
                return AgentResponse[Any](
                    messages=[
                        Message(
                            role="assistant",
                            contents=[
                                (
                                    '{"terminate": false, "reason": "Selecting alpha", '
                                    '"next_speaker": "alpha", "final_message": null}'
                                )
                            ],
                            author_name=self.name,
                        )
                    ],
                    value=payload,
                )

            payload = {
                "terminate": True,
                "reason": "Task complete",
                "next_speaker": None,
                "final_message": "dynamic manager final",
            }
            return AgentResponse[Any](
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            (
                                '{"terminate": true, "reason": "Task complete", '
                                '"next_speaker": null, "final_message": "dynamic manager final"}'
                            )
                        ],
                        author_name=self.name,
                    )
                ],
                value=payload,
            )

    def agent_factory() -> Agent:
        nonlocal factory_call_count
        factory_call_count += 1
        return cast(Agent, DynamicManagerAgent())

    alpha = StubAgent("alpha", "reply from alpha")
    beta = StubAgent("beta", "reply from beta")

    workflow = GroupChatBuilder(participants=[alpha, beta], orchestrator_agent=agent_factory).build()

    # Factory should be called during build
    assert factory_call_count == 1

    outputs: list[WorkflowEvent] = []
    async for event in workflow.run("coordinate task", stream=True):
        if event.type == "output":
            outputs.append(event)

    assert len(outputs) == 1
    # Streaming mode: terminal yield is AgentResponseUpdate. The DynamicManagerAgent
    # terminates after second call with final_message.
    final_update = outputs[0].data
    assert isinstance(final_update, AgentResponseUpdate)
    assert final_update.text == "dynamic manager final"


def test_group_chat_with_orchestrator_factory_returning_base_orchestrator():
    """Test that orchestrator_factory returning BaseGroupChatOrchestrator is used as-is."""
    factory_call_count = 0
    selector = make_sequence_selector()

    def orchestrator_factory() -> BaseGroupChatOrchestrator:
        nonlocal factory_call_count
        factory_call_count += 1
        from agent_framework.orchestrations import GroupChatOrchestrator

        from agent_framework_orchestrations._base_group_chat_orchestrator import ParticipantRegistry

        # Create a custom orchestrator; when returning BaseGroupChatOrchestrator,
        # the builder uses it as-is without modifying its participant registry
        return GroupChatOrchestrator(
            id="custom_orchestrator",
            participant_registry=ParticipantRegistry([]),
            selection_func=selector,
            max_rounds=2,
        )

    alpha = StubAgent("alpha", "reply from alpha")

    workflow = GroupChatBuilder(participants=[alpha], orchestrator=orchestrator_factory).build()

    # Factory should be called during build
    assert factory_call_count == 1
    # Verify the custom orchestrator is in the workflow
    assert "custom_orchestrator" in workflow.executors


async def test_group_chat_orchestrator_factory_reusable_builder():
    """Test that the builder can be reused to build multiple workflows with orchestrator factory."""
    factory_call_count = 0

    def agent_factory() -> Agent:
        nonlocal factory_call_count
        factory_call_count += 1
        return cast(Agent, StubManagerAgent())

    alpha = StubAgent("alpha", "reply from alpha")
    beta = StubAgent("beta", "reply from beta")

    builder = GroupChatBuilder(participants=[alpha, beta], orchestrator_agent=agent_factory)

    # Build first workflow
    wf1 = builder.build()
    assert factory_call_count == 1

    # Build second workflow
    wf2 = builder.build()
    assert factory_call_count == 2

    # Verify that the two workflows have different orchestrator instances
    assert wf1.executors["manager_agent"] is not wf2.executors["manager_agent"]


def test_group_chat_orchestrator_factory_invalid_return_type():
    """Test that orchestrator_factory raising error for invalid return type."""

    def invalid_factory() -> Any:
        return "invalid type"

    alpha = StubAgent("alpha", "reply from alpha")

    with pytest.raises(
        TypeError,
        match=r"Orchestrator factory must return Agent or BaseGroupChatOrchestrator instance",
    ):
        GroupChatBuilder(participants=[alpha], orchestrator=invalid_factory).build()

    with pytest.raises(
        TypeError,
        match=r"Orchestrator factory must return Agent or BaseGroupChatOrchestrator instance",
    ):
        GroupChatBuilder(participants=[alpha], orchestrator_agent=invalid_factory).build()


# endregion
