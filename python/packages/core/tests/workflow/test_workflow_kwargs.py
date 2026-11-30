# Copyright (c) Microsoft. All rights reserved.

from collections.abc import AsyncIterable, Awaitable, Mapping
from typing import TYPE_CHECKING, Any, Literal, overload

import pytest

pytest.importorskip("agent_framework_orchestrations")

from agent_framework import (
    AgentResponse,
    AgentResponseUpdate,
    AgentRunInputs,
    AgentSession,
    BaseAgent,
    Content,
    FunctionTool,
    Message,
    ResponseStream,
    WorkflowInvocationKwargs,
    WorkflowRunState,
)
from agent_framework._workflows._const import (
    GLOBAL_KWARGS_KEY,
    RAW_CLIENT_KWARGS_KEY,
    RAW_FUNCTION_INVOCATION_KWARGS_KEY,
    RESOLVED_WORKFLOW_RUN_KWARGS_KEY,
    WORKFLOW_RUN_KWARGS_KEY,
)
from agent_framework.orchestrations import (
    ConcurrentBuilder,
    GroupChatBuilder,
    GroupChatState,
    HandoffBuilder,
    SequentialBuilder,
)

if TYPE_CHECKING:
    from _pytest.logging import LogCaptureFixture


# Track kwargs received by tools during test execution
class _KwargsCapturingAgent(BaseAgent):
    """Test agent that captures kwargs passed to run."""

    captured_kwargs: list[dict[str, Any]]

    def __init__(self, name: str = "test_agent") -> None:
        super().__init__(name=name, description="Test agent for kwargs capture")
        self.captured_kwargs = []

    @overload
    def run(
        self,
        messages: AgentRunInputs | None = ...,
        *,
        stream: Literal[False] = ...,
        session: AgentSession | None = ...,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse[Any]]: ...
    @overload
    def run(
        self,
        messages: AgentRunInputs | None = ...,
        *,
        stream: Literal[True],
        session: AgentSession | None = ...,
        **kwargs: Any,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]: ...

    def run(
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse[Any]] | ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
        self.captured_kwargs.append(dict(kwargs))
        if stream:

            async def _stream() -> AsyncIterable[AgentResponseUpdate]:
                yield AgentResponseUpdate(contents=[Content.from_text(text=f"{self.name} response")])

            return ResponseStream(_stream(), finalizer=AgentResponse.from_updates)

        async def _run() -> AgentResponse:
            return AgentResponse(messages=[Message("assistant", [f"{self.name} response"])])

        return _run()


# region Sequential Builder Tests


async def test_sequential_kwargs_flow_to_agent() -> None:
    """Test that function_invocation_kwargs passed to SequentialBuilder workflow flow through to agent."""
    agent = _KwargsCapturingAgent(name="seq_agent")
    workflow = SequentialBuilder(participants=[agent]).build()

    fi_kwargs = {"endpoint": "https://api.example.com", "version": "v1"}

    async for event in workflow.run(
        "test message",
        stream=True,
        function_invocation_kwargs=fi_kwargs,
    ):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # Verify agent received kwargs
    assert len(agent.captured_kwargs) >= 1, "Agent should have been invoked at least once"
    received = agent.captured_kwargs[0]
    assert received.get("function_invocation_kwargs") == fi_kwargs


async def test_sequential_kwargs_flow_to_multiple_agents() -> None:
    """Test that function_invocation_kwargs flow to all agents in a sequential workflow."""
    agent1 = _KwargsCapturingAgent(name="agent1")
    agent2 = _KwargsCapturingAgent(name="agent2")
    workflow = SequentialBuilder(participants=[agent1, agent2]).build()

    fi_kwargs = {"key": "value"}

    async for event in workflow.run("test", function_invocation_kwargs=fi_kwargs, stream=True):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # Both agents should have received kwargs
    assert len(agent1.captured_kwargs) >= 1, "First agent should be invoked"
    assert len(agent2.captured_kwargs) >= 1, "Second agent should be invoked"
    assert agent1.captured_kwargs[0].get("function_invocation_kwargs") == fi_kwargs
    assert agent2.captured_kwargs[0].get("function_invocation_kwargs") == fi_kwargs


async def test_sequential_run_kwargs_flow() -> None:
    """Test that function_invocation_kwargs flow through workflow.run() (non-streaming)."""
    agent = _KwargsCapturingAgent(name="run_agent")
    workflow = SequentialBuilder(participants=[agent]).build()

    _ = await workflow.run("test message", function_invocation_kwargs={"test": True})

    assert len(agent.captured_kwargs) >= 1
    assert agent.captured_kwargs[0].get("function_invocation_kwargs") == {"test": True}


async def test_sequential_run_non_streaming_kwargs_flow() -> None:
    """Test workflow.run(function_invocation_kwargs=...) non-streaming path."""
    agent = _KwargsCapturingAgent(name="options_agent")
    workflow = SequentialBuilder(participants=[agent]).build()

    fi_kwargs = {"session_id": "abc123"}

    _ = await workflow.run(
        "test message",
        function_invocation_kwargs=fi_kwargs,
    )

    assert len(agent.captured_kwargs) >= 1
    assert agent.captured_kwargs[0].get("function_invocation_kwargs") == fi_kwargs


# endregion


# region Concurrent Builder Tests


async def test_concurrent_kwargs_flow_to_agents() -> None:
    """Test that function_invocation_kwargs flow to all agents in a concurrent workflow."""
    agent1 = _KwargsCapturingAgent(name="concurrent1")
    agent2 = _KwargsCapturingAgent(name="concurrent2")
    workflow = ConcurrentBuilder(participants=[agent1, agent2]).build()

    fi_kwargs = {"batch_id": "123"}

    async for event in workflow.run(
        "concurrent test",
        stream=True,
        function_invocation_kwargs=fi_kwargs,
    ):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # Both agents should have received kwargs
    assert len(agent1.captured_kwargs) >= 1, "First concurrent agent should be invoked"
    assert len(agent2.captured_kwargs) >= 1, "Second concurrent agent should be invoked"

    for agent in [agent1, agent2]:
        received = agent.captured_kwargs[0]
        assert received.get("function_invocation_kwargs") == fi_kwargs


# endregion


# region GroupChat Builder Tests


async def test_groupchat_kwargs_flow_to_agents() -> None:
    """Test that function_invocation_kwargs flow to agents in a group chat workflow."""
    agent1 = _KwargsCapturingAgent(name="chat1")
    agent2 = _KwargsCapturingAgent(name="chat2")

    # Simple selector that takes GroupChatStateSnapshot
    turn_count = 0

    def simple_selector(state: GroupChatState) -> str:
        nonlocal turn_count
        turn_count += 1
        if turn_count > 2:  # Loop after two turns for test
            turn_count = 0
        # state is a Mapping - access via dict syntax
        names = list(state.participants.keys())
        return names[(turn_count - 1) % len(names)]

    workflow = GroupChatBuilder(
        participants=[agent1, agent2],
        max_rounds=2,  # Limit rounds to prevent infinite loop
        selection_func=simple_selector,
    ).build()

    fi_kwargs = {"session_id": "group123"}

    async for event in workflow.run("group chat test", function_invocation_kwargs=fi_kwargs, stream=True):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # At least one agent should have received kwargs
    all_kwargs = agent1.captured_kwargs + agent2.captured_kwargs
    assert len(all_kwargs) >= 1, "At least one agent should be invoked in group chat"

    for received in all_kwargs:
        assert received.get("function_invocation_kwargs") == fi_kwargs


# endregion


# region State Verification Tests


async def test_kwargs_stored_in_state() -> None:
    """Test that function_invocation_kwargs are stored in State with the correct key."""
    from typing import Never

    from agent_framework import AgentResponse, Executor, WorkflowContext, handler

    stored_kwargs: dict[str, Any] | None = None

    class _StateInspector(Executor):
        @handler
        async def inspect(self, msgs: list[Message], ctx: WorkflowContext[Never, AgentResponse]) -> None:  # type: ignore[valid-type]
            nonlocal stored_kwargs
            stored_kwargs = ctx.get_state(WORKFLOW_RUN_KWARGS_KEY)
            await ctx.yield_output(AgentResponse(messages=msgs))

    inspector = _StateInspector(id="inspector")
    workflow = SequentialBuilder(participants=[inspector]).build()

    async for event in workflow.run("test", function_invocation_kwargs={"my_kwarg": "my_value"}, stream=True):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    assert stored_kwargs is not None, "kwargs should be stored in State"
    assert "function_invocation_kwargs" in stored_kwargs


async def test_empty_kwargs_stored_as_empty_dict() -> None:
    """Test that empty kwargs are stored as empty dict in State."""
    from typing import Never

    from agent_framework import AgentResponse, Executor, WorkflowContext, handler

    stored_kwargs: Any = "NOT_CHECKED"

    class _StateChecker(Executor):
        @handler
        async def check(self, msgs: list[Message], ctx: WorkflowContext[Never, AgentResponse]) -> None:  # type: ignore[valid-type]
            nonlocal stored_kwargs
            stored_kwargs = ctx.get_state(WORKFLOW_RUN_KWARGS_KEY)
            await ctx.yield_output(AgentResponse(messages=msgs))

    checker = _StateChecker(id="checker")
    workflow = SequentialBuilder(participants=[checker]).build()

    # Run without any kwargs
    async for event in workflow.run("test", stream=True):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # State should have empty dict when no kwargs provided
    assert stored_kwargs == {}, f"Expected empty dict, got: {stored_kwargs}"


# endregion


# region Edge Cases


async def test_kwargs_with_complex_nested_data() -> None:
    """Test that complex nested data structures flow through correctly via function_invocation_kwargs."""
    agent = _KwargsCapturingAgent(name="nested_test")
    workflow = SequentialBuilder(participants=[agent]).build()

    complex_data = {
        "level1": {
            "level2": {
                "level3": ["a", "b", "c"],
                "number": 42,
            },
            "list": [1, 2, {"nested": True}],
        },
        "tuple_like": [1, 2, 3],
    }

    async for event in workflow.run("test", function_invocation_kwargs=complex_data, stream=True):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    assert len(agent.captured_kwargs) >= 1
    received = agent.captured_kwargs[0]
    assert received.get("function_invocation_kwargs") == complex_data


async def test_kwargs_preserved_on_response_continuation() -> None:
    """Test that function_invocation_kwargs are preserved when continuing a paused workflow with run(responses=...).

    Regression test for #4293: kwargs were overwritten to {} on continuation calls.
    """

    class _ApprovalCapturingAgent(BaseAgent):
        """Agent that pauses for approval on first call and captures kwargs on every call."""

        captured_kwargs: list[dict[str, Any]]
        _asked: bool

        def __init__(self) -> None:
            super().__init__(name="approval_agent", description="Test agent")
            self.captured_kwargs = []
            self._asked = False

        @overload
        def run(
            self,
            messages: AgentRunInputs | None = ...,
            *,
            stream: Literal[False] = ...,
            session: AgentSession | None = ...,
            **kwargs: Any,
        ) -> Awaitable[AgentResponse[Any]]: ...
        @overload
        def run(
            self,
            messages: AgentRunInputs | None = ...,
            *,
            stream: Literal[True],
            session: AgentSession | None = ...,
            **kwargs: Any,
        ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]: ...

        def run(
            self,
            messages: AgentRunInputs | None = None,
            *,
            stream: bool = False,
            session: AgentSession | None = None,
            **kwargs: Any,
        ) -> Awaitable[AgentResponse[Any]] | ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
            self.captured_kwargs.append(dict(kwargs))
            if not self._asked:
                self._asked = True

                async def _pause() -> AgentResponse:
                    call = Content.from_function_call(call_id="c1", name="do_thing", arguments="{}")
                    req = Content.from_function_approval_request(id="r1", function_call=call)
                    return AgentResponse(messages=[Message("assistant", [req])])

                return _pause()

            async def _done() -> AgentResponse:
                return AgentResponse(messages=[Message("assistant", ["done"])])

            return _done()

    from agent_framework import WorkflowBuilder

    agent = _ApprovalCapturingAgent()
    workflow = WorkflowBuilder(start_executor=agent, output_from=[agent]).build()

    # Initial run with function_invocation_kwargs — workflow should pause for approval
    fi_kwargs = {"token": "abc"}
    result = await workflow.run("go", function_invocation_kwargs=fi_kwargs)
    request_events = result.get_request_info_events()
    assert len(request_events) == 1

    # Continue with responses only — no new kwargs
    approval = request_events[0]
    await workflow.run(responses={approval.request_id: approval.data.to_function_approval_response(True)})

    # Both calls should have received the original function_invocation_kwargs
    assert len(agent.captured_kwargs) == 2
    assert agent.captured_kwargs[0].get("function_invocation_kwargs") == fi_kwargs
    assert agent.captured_kwargs[1].get("function_invocation_kwargs") == fi_kwargs, (
        f"kwargs should be preserved on continuation, got: {agent.captured_kwargs[1]}"
    )


async def test_kwargs_reset_context_stores_empty_dict() -> None:
    """Test that reset_context=True with no kwargs stores an empty dict.

    This exercises the `elif reset_context` branch that ensures WORKFLOW_RUN_KWARGS_KEY
    is always populated after a fresh run, even when no kwargs are provided.
    """
    agent = _KwargsCapturingAgent(name="reset_ctx_test")

    workflow = SequentialBuilder(participants=[agent]).build()

    # Run with no kwargs and reset_context=True (the default for a fresh run)
    async for event in workflow.run("test", stream=True):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    assert len(agent.captured_kwargs) >= 1
    received = agent.captured_kwargs[0]
    assert received.get("function_invocation_kwargs") is None
    assert received.get("client_kwargs") is None


# endregion


# region Handoff Builder Tests


@pytest.mark.xfail(reason="Handoff workflow does not yet propagate kwargs to agents")
async def test_handoff_kwargs_flow_to_agents() -> None:
    """Test that function_invocation_kwargs flow to agents in a handoff workflow."""
    agent1 = _KwargsCapturingAgent(name="coordinator")
    agent2 = _KwargsCapturingAgent(name="specialist")

    workflow = (
        HandoffBuilder(termination_condition=lambda conv: len(conv) >= 4)
        .participants([agent1, agent2])  # type: ignore[list-item]  # ty: ignore[invalid-argument-type]
        .with_start_agent(agent1)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        .with_autonomous_mode()
        .build()
    )

    fi_kwargs = {"session_id": "handoff123"}

    async for event in workflow.run("handoff test", function_invocation_kwargs=fi_kwargs, stream=True):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # Coordinator agent should have received kwargs
    assert len(agent1.captured_kwargs) >= 1, "Coordinator should be invoked in handoff"
    assert agent1.captured_kwargs[0].get("function_invocation_kwargs") == fi_kwargs


# endregion


# region Magentic Builder Tests


async def test_magentic_kwargs_flow_to_agents() -> None:
    """Test that kwargs flow to agents in a magentic workflow via MagenticAgentExecutor."""
    from agent_framework_orchestrations._magentic import (
        MagenticContext,
        MagenticManagerBase,
        MagenticProgressLedger,
        MagenticProgressLedgerItem,
    )

    from agent_framework.orchestrations import MagenticBuilder

    # Create a mock manager that completes after one round
    class _MockManager(MagenticManagerBase):
        def __init__(self) -> None:
            super().__init__(max_stall_count=3, max_reset_count=None, max_round_count=2)
            self.task_ledger = None

        async def plan(self, magentic_context: MagenticContext) -> Message:
            return Message(role="assistant", contents=["Plan: Test task"], author_name="manager")

        async def replan(self, magentic_context: MagenticContext) -> Message:
            return Message(role="assistant", contents=["Replan: Test task"], author_name="manager")

        async def create_progress_ledger(self, magentic_context: MagenticContext) -> MagenticProgressLedger:
            # Return completed on first call
            return MagenticProgressLedger(
                is_request_satisfied=MagenticProgressLedgerItem(answer=True, reason="Done"),
                is_progress_being_made=MagenticProgressLedgerItem(answer=True, reason="Progress"),
                is_in_loop=MagenticProgressLedgerItem(answer=False, reason="Not looping"),
                instruction_or_question=MagenticProgressLedgerItem(answer="Complete", reason="Done"),
                next_speaker=MagenticProgressLedgerItem(answer="agent1", reason="First"),
            )

        async def prepare_final_answer(self, magentic_context: MagenticContext) -> Message:
            return Message(role="assistant", contents=["Final answer"], author_name="manager")

    agent = _KwargsCapturingAgent(name="agent1")
    manager = _MockManager()

    workflow = MagenticBuilder(participants=[agent], manager=manager).build()

    custom_data = {"session_id": "magentic123"}

    async for event in workflow.run("magentic test", function_invocation_kwargs=custom_data, stream=True):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # The workflow completes immediately via prepare_final_answer without invoking agents
    # because is_request_satisfied=True. This test verifies the kwargs storage path works.
    # A more comprehensive integration test would require the manager to select an agent.


async def test_magentic_kwargs_stored_in_state() -> None:
    """Test that kwargs are stored in State when using MagenticWorkflow.run()."""
    from agent_framework_orchestrations._magentic import (
        MagenticContext,
        MagenticManagerBase,
        MagenticProgressLedger,
        MagenticProgressLedgerItem,
    )

    from agent_framework.orchestrations import MagenticBuilder

    class _MockManager(MagenticManagerBase):
        def __init__(self) -> None:
            super().__init__(max_stall_count=3, max_reset_count=None, max_round_count=1)
            self.task_ledger = None

        async def plan(self, magentic_context: MagenticContext) -> Message:
            return Message(role="assistant", contents=["Plan"], author_name="manager")

        async def replan(self, magentic_context: MagenticContext) -> Message:
            return Message(role="assistant", contents=["Replan"], author_name="manager")

        async def create_progress_ledger(self, magentic_context: MagenticContext) -> MagenticProgressLedger:
            return MagenticProgressLedger(
                is_request_satisfied=MagenticProgressLedgerItem(answer=True, reason="Done"),
                is_progress_being_made=MagenticProgressLedgerItem(answer=True, reason="Progress"),
                is_in_loop=MagenticProgressLedgerItem(answer=False, reason="Not looping"),
                instruction_or_question=MagenticProgressLedgerItem(answer="Done", reason="Done"),
                next_speaker=MagenticProgressLedgerItem(answer="agent1", reason="First"),
            )

        async def prepare_final_answer(self, magentic_context: MagenticContext) -> Message:
            return Message(role="assistant", contents=["Final"], author_name="manager")

    agent = _KwargsCapturingAgent(name="agent1")
    manager = _MockManager()

    magentic_workflow = MagenticBuilder(participants=[agent], manager=manager).build()

    # Use MagenticWorkflow.run() which goes through the kwargs attachment path
    custom_data = {"magentic_key": "magentic_value"}

    async for event in magentic_workflow.run("test task", function_invocation_kwargs=custom_data, stream=True):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # Verify the workflow completed (kwargs were stored, even if agent wasn't invoked)
    # The test validates the code path through MagenticWorkflow.run(stream=True, ) -> _MagenticStartMessage


# endregion


# region WorkflowAgent (as_agent) kwargs Tests


async def test_workflow_as_agent_run_propagates_kwargs_to_underlying_agent() -> None:
    """Test that function_invocation_kwargs passed to workflow_agent.run() flow through to the underlying agents."""
    agent = _KwargsCapturingAgent(name="inner_agent")
    workflow = SequentialBuilder(participants=[agent]).build()
    workflow_agent = workflow.as_agent(name="TestWorkflowAgent")

    fi_kwargs = {"endpoint": "https://api.example.com", "version": "v1"}

    _ = await workflow_agent.run(
        "test message",
        function_invocation_kwargs=fi_kwargs,
    )

    # Verify inner agent received kwargs
    assert len(agent.captured_kwargs) >= 1, "Inner agent should have been invoked at least once"
    received = agent.captured_kwargs[0]
    assert received.get("function_invocation_kwargs") == fi_kwargs


async def test_workflow_as_agent_run_normalizes_tools_for_underlying_agent() -> None:
    """Tools passed to workflow.as_agent().run() are normalized before reaching the underlying agent."""
    agent = _KwargsCapturingAgent(name="inner_agent")
    workflow = SequentialBuilder(participants=[agent]).build()
    workflow_agent = workflow.as_agent(name="TestWorkflowAgent")

    def client_tool() -> str:
        return "client result"

    _ = await workflow_agent.run("test message", tools=client_tool)

    assert len(agent.captured_kwargs) >= 1, "Inner agent should have been invoked at least once"
    received_tools = agent.captured_kwargs[0].get("tools")
    assert isinstance(received_tools, list)
    assert len(received_tools) == 1
    assert isinstance(received_tools[0], FunctionTool)
    assert received_tools[0].name == "client_tool"


async def test_workflow_tools_do_not_break_exact_supports_agent_run_signature() -> None:
    """Runtime tools do not reach an agent whose documented run contract has no tools keyword."""

    class ExactSignatureAgent(BaseAgent):
        @overload
        def run(
            self,
            messages: AgentRunInputs | None = ...,
            *,
            stream: Literal[False] = ...,
            session: AgentSession | None = ...,
            function_invocation_kwargs: Mapping[str, Any] | None = ...,
            client_kwargs: Mapping[str, Any] | None = ...,
        ) -> Awaitable[AgentResponse[Any]]: ...

        @overload
        def run(
            self,
            messages: AgentRunInputs | None = ...,
            *,
            stream: Literal[True],
            session: AgentSession | None = ...,
            function_invocation_kwargs: Mapping[str, Any] | None = ...,
            client_kwargs: Mapping[str, Any] | None = ...,
        ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]: ...

        def run(
            self,
            messages: AgentRunInputs | None = None,
            *,
            stream: bool = False,
            session: AgentSession | None = None,
            function_invocation_kwargs: Mapping[str, Any] | None = None,
            client_kwargs: Mapping[str, Any] | None = None,
        ) -> Awaitable[AgentResponse[Any]] | ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
            del messages, session, function_invocation_kwargs, client_kwargs
            if stream:

                async def _stream() -> AsyncIterable[AgentResponseUpdate]:
                    yield AgentResponseUpdate(contents=[Content.from_text(text="exact response")])

                return ResponseStream(_stream(), finalizer=AgentResponse.from_updates)

            async def _run() -> AgentResponse[Any]:
                return AgentResponse(messages=[Message(role="assistant", contents=["exact response"])])

            return _run()

    workflow = SequentialBuilder(participants=[ExactSignatureAgent(name="exact")]).build()

    result = await workflow.run("test message", tools=[object()])

    assert "exact response" in str(result.get_outputs()[0])


async def test_workflow_cancellation_normalizes_tools_for_resumed_agent() -> None:
    """Tools passed to cancellation are normalized before the owning agent resumes."""

    class ApprovalRequestAgent(BaseAgent):
        def __init__(self) -> None:
            super().__init__(name="approval_agent", description="Requests two approvals")
            self.run_count = 0
            self.resumed_tools: Any = None

        @overload
        def run(
            self,
            messages: AgentRunInputs | None = ...,
            *,
            stream: Literal[False] = ...,
            session: AgentSession | None = ...,
            **kwargs: Any,
        ) -> Awaitable[AgentResponse[Any]]: ...

        @overload
        def run(
            self,
            messages: AgentRunInputs | None = ...,
            *,
            stream: Literal[True],
            session: AgentSession | None = ...,
            **kwargs: Any,
        ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]: ...

        def run(
            self,
            messages: AgentRunInputs | None = None,
            *,
            stream: bool = False,
            session: AgentSession | None = None,
            **kwargs: Any,
        ) -> Awaitable[AgentResponse[Any]] | ResponseStream[AgentResponseUpdate, AgentResponse[Any]]:
            del messages, session

            async def _run() -> AgentResponse[Any]:
                self.run_count += 1
                if self.run_count == 1:
                    requests = [
                        Content.from_function_approval_request(
                            id=f"approval-{index}",
                            function_call=Content.from_function_call(
                                call_id=f"call-{index}",
                                name="client_tool",
                                arguments={},
                            ),
                        )
                        for index in range(2)
                    ]
                    return AgentResponse(messages=[Message(role="assistant", contents=requests)])
                self.resumed_tools = kwargs.get("tools")
                return AgentResponse(messages=[Message(role="assistant", contents=["resumed"])])

            if stream:

                async def _stream() -> AsyncIterable[AgentResponseUpdate]:
                    response = await _run()
                    yield AgentResponseUpdate(contents=response.messages[0].contents, role="assistant")

                return ResponseStream(_stream(), finalizer=AgentResponse.from_updates)
            return _run()

    agent = ApprovalRequestAgent()
    workflow = SequentialBuilder(participants=[agent]).build()
    paused = await workflow.run("start")
    first_request, second_request = paused.get_request_info_events()
    _ = await workflow.run(
        responses={
            first_request.request_id: first_request.data.to_function_approval_response(True),
        }
    )

    def client_tool() -> str:
        return "client result"

    _ = await workflow.cancel_pending_requests([second_request.request_id], tools=client_tool)

    assert isinstance(agent.resumed_tools, list)
    assert len(agent.resumed_tools) == 1
    assert isinstance(agent.resumed_tools[0], FunctionTool)
    assert agent.resumed_tools[0].name == "client_tool"


async def test_workflow_as_agent_run_stream_propagates_kwargs_to_underlying_agent() -> None:
    """Test that function_invocation_kwargs passed to workflow_agent.run(stream=True) flow through."""
    agent = _KwargsCapturingAgent(name="inner_agent")
    workflow = SequentialBuilder(participants=[agent]).build()
    workflow_agent = workflow.as_agent(name="TestWorkflowAgent")

    fi_kwargs = {"session_id": "xyz123"}

    async for _ in workflow_agent.run(
        "test message",
        stream=True,
        function_invocation_kwargs=fi_kwargs,
    ):
        pass

    # Verify inner agent received kwargs
    assert len(agent.captured_kwargs) >= 1, "Inner agent should have been invoked at least once"
    received = agent.captured_kwargs[0]
    assert received.get("function_invocation_kwargs") == fi_kwargs


async def test_workflow_as_agent_propagates_kwargs_to_multiple_agents() -> None:
    """Test that function_invocation_kwargs flow to all agents when using workflow.as_agent()."""
    agent1 = _KwargsCapturingAgent(name="agent1")
    agent2 = _KwargsCapturingAgent(name="agent2")
    workflow = SequentialBuilder(participants=[agent1, agent2]).build()
    workflow_agent = workflow.as_agent(name="MultiAgentWorkflow")

    fi_kwargs = {"batch_id": "batch-001"}

    _ = await workflow_agent.run("test message", function_invocation_kwargs=fi_kwargs)

    # Both agents should have received kwargs
    assert len(agent1.captured_kwargs) >= 1, "First agent should be invoked"
    assert len(agent2.captured_kwargs) >= 1, "Second agent should be invoked"
    assert agent1.captured_kwargs[0].get("function_invocation_kwargs") == fi_kwargs
    assert agent2.captured_kwargs[0].get("function_invocation_kwargs") == fi_kwargs


async def test_workflow_as_agent_kwargs_with_complex_nested_data() -> None:
    """Test that complex nested data structures flow through correctly via as_agent()."""
    agent = _KwargsCapturingAgent(name="nested_agent")
    workflow = SequentialBuilder(participants=[agent]).build()
    workflow_agent = workflow.as_agent(name="NestedDataWorkflow")

    complex_data = {
        "level1": {
            "level2": {
                "level3": ["a", "b", "c"],
                "number": 42,
            },
            "list": [1, 2, {"nested": True}],
        },
    }

    _ = await workflow_agent.run("test", function_invocation_kwargs=complex_data)

    assert len(agent.captured_kwargs) >= 1
    received = agent.captured_kwargs[0]
    assert received.get("function_invocation_kwargs") == complex_data


async def test_continuation_tools_preserve_existing_invocation_kwargs() -> None:
    """Supplying request-scoped tools on resume does not replace stored invocation kwargs."""
    from agent_framework import Executor, WorkflowBuilder, WorkflowContext, handler, response_handler

    captured_run_kwargs: list[dict[str, Any]] = []

    class RequestingExecutor(Executor):
        @handler
        async def start(self, messages: list[Message], ctx: WorkflowContext[Any, Any]) -> None:
            del messages
            await ctx.request_info("Continue?", str, request_id="continue-request")

        @response_handler
        async def resume(self, request: str, response: str, ctx: WorkflowContext[Any, Any]) -> None:
            del request, response
            captured_run_kwargs.append(ctx.get_state(WORKFLOW_RUN_KWARGS_KEY, {}))
            await ctx.yield_output("resumed")  # type: ignore[arg-type]

    workflow = WorkflowBuilder(start_executor=RequestingExecutor(id="requester")).build()
    function_kwargs = {"api_key": "secret"}
    client_kwargs = {"model": "test-model"}

    _ = await workflow.run(
        [Message(role="user", contents=["start"])],
        function_invocation_kwargs=function_kwargs,
        client_kwargs=client_kwargs,
    )
    _ = await workflow.run(responses={"continue-request": "yes"}, tools=[object()])

    assert captured_run_kwargs == [
        {
            "function_invocation_kwargs": {"__global__": function_kwargs},
            "client_kwargs": {"__global__": client_kwargs},
        }
    ]


async def test_runtime_tools_are_not_written_to_checkpoints(tmp_path) -> None:
    """Request-scoped tools do not enter serialized workflow state."""
    from agent_framework import FileCheckpointStorage

    agent = _KwargsCapturingAgent(name="checkpoint_agent")
    workflow = SequentialBuilder(participants=[agent]).build()
    storage = FileCheckpointStorage(tmp_path)
    runtime_tool = lambda: None  # noqa: E731

    _ = await workflow.run("checkpoint tools", tools=[runtime_tool], checkpoint_storage=storage)

    checkpoints = await storage.list_checkpoints(workflow_name=workflow.name)
    assert checkpoints
    for checkpoint in checkpoints:
        run_kwargs = checkpoint.state.get(WORKFLOW_RUN_KWARGS_KEY, {})
        assert "tools" not in run_kwargs


@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
async def test_collision_free_kwargs_survive_file_checkpoint_restore(tmp_path: Any, kwargs_channel: str) -> None:
    """A real __global__ executor remains distinct after file serialization and restore."""
    from agent_framework_orchestrations._orchestration_request_info import AgentRequestInfoResponse

    from agent_framework import FileCheckpointStorage

    storage = FileCheckpointStorage(
        tmp_path,
        allowed_checkpoint_types=[
            "agent_framework_orchestrations._orchestration_request_info:AgentRequestInfoResponse"
        ],
    )

    def build_workflow() -> tuple[Any, _KwargsCapturingAgent, _KwargsCapturingAgent]:
        global_agent = _KwargsCapturingAgent(name="__global__")
        sibling = _KwargsCapturingAgent(name="sibling")
        workflow = (
            SequentialBuilder(participants=[global_agent, sibling], checkpoint_storage=storage)
            .with_request_info(agents=[global_agent])
            .build()
        )
        return workflow, global_agent, sibling

    workflow, global_agent, _ = build_workflow()
    invocation_kwargs = WorkflowInvocationKwargs(
        global_kwargs={"shared": "G", "overridden": "global"},
        executor_kwargs={"__global__": {"special": "A", "overridden": "specific"}},
    )
    if kwargs_channel == "function_invocation_kwargs":
        paused = await workflow.run("test", function_invocation_kwargs=invocation_kwargs)
    else:
        paused = await workflow.run("test", client_kwargs=invocation_kwargs)
    [request] = paused.get_request_info_events()
    assert global_agent.captured_kwargs[0].get(kwargs_channel) == {
        "shared": "G",
        "special": "A",
        "overridden": "specific",
    }

    checkpoints = await storage.list_checkpoints(workflow_name=workflow.name)
    checkpoint = max(
        (item for item in checkpoints if item.pending_request_info_events),
        key=lambda item: item.timestamp,
    )
    resolved_state = checkpoint.state[RESOLVED_WORKFLOW_RUN_KWARGS_KEY]
    assert resolved_state[kwargs_channel] == {
        "global_kwargs": {"shared": "G", "overridden": "global"},
        "executor_kwargs": {"__global__": {"special": "A", "overridden": "specific"}},
    }

    resumed_workflow, _, resumed_sibling = build_workflow()
    resumed = await resumed_workflow.run(checkpoint_id=checkpoint.checkpoint_id)
    [resumed_request] = resumed.get_request_info_events()
    assert resumed_request.request_id == request.request_id
    await resumed_workflow.run(
        responses={resumed_request.request_id: AgentRequestInfoResponse.approve()},
    )
    assert resumed_sibling.captured_kwargs[0].get(kwargs_channel) == {
        "shared": "G",
        "overridden": "global",
    }


@pytest.mark.parametrize(
    ("legacy_resolved", "expected"),
    [
        ({GLOBAL_KWARGS_KEY: {"shared": "G"}}, {"shared": "G"}),
        ({"sibling": {"specific": "B"}}, {"specific": "B"}),
    ],
    ids=["global", "per-executor"],
)
@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
async def test_legacy_kwargs_file_checkpoint_remains_readable(
    tmp_path: Any,
    kwargs_channel: str,
    legacy_resolved: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    """Non-ambiguous legacy dict state remains readable after file restore."""
    from agent_framework_orchestrations._orchestration_request_info import AgentRequestInfoResponse

    from agent_framework import FileCheckpointStorage

    storage = FileCheckpointStorage(
        tmp_path,
        allowed_checkpoint_types=[
            "agent_framework_orchestrations._orchestration_request_info:AgentRequestInfoResponse"
        ],
    )

    def build_workflow() -> tuple[Any, _KwargsCapturingAgent]:
        first = _KwargsCapturingAgent(name="first")
        sibling = _KwargsCapturingAgent(name="sibling")
        workflow = (
            SequentialBuilder(participants=[first, sibling], checkpoint_storage=storage)
            .with_request_info(agents=[first])
            .build()
        )
        return workflow, sibling

    workflow, _ = build_workflow()
    if kwargs_channel == "function_invocation_kwargs":
        paused = await workflow.run("test", function_invocation_kwargs={"seed": True})
    else:
        paused = await workflow.run("test", client_kwargs={"seed": True})
    [request] = paused.get_request_info_events()
    checkpoints = await storage.list_checkpoints(workflow_name=workflow.name)
    checkpoint = max(
        (item for item in checkpoints if item.pending_request_info_events),
        key=lambda item: item.timestamp,
    )
    run_kwargs = checkpoint.state[WORKFLOW_RUN_KWARGS_KEY]
    run_kwargs[kwargs_channel] = legacy_resolved
    run_kwargs.pop(
        RAW_FUNCTION_INVOCATION_KWARGS_KEY if kwargs_channel == "function_invocation_kwargs" else RAW_CLIENT_KWARGS_KEY,
        None,
    )
    checkpoint.state.pop(RESOLVED_WORKFLOW_RUN_KWARGS_KEY, None)
    await storage.save(checkpoint)

    resumed_workflow, resumed_sibling = build_workflow()
    resumed = await resumed_workflow.run(checkpoint_id=checkpoint.checkpoint_id)
    [resumed_request] = resumed.get_request_info_events()
    assert resumed_request.request_id == request.request_id
    await resumed_workflow.run(
        responses={resumed_request.request_id: AgentRequestInfoResponse.approve()},
    )
    assert resumed_sibling.captured_kwargs[0].get(kwargs_channel) == expected


# endregion


# region SubWorkflow (WorkflowExecutor) Tests


async def test_subworkflow_kwargs_propagation() -> None:
    """Test that kwargs are propagated to subworkflows.

    Verifies kwargs passed to parent workflow.run() flow through to agents
    in subworkflows wrapped by WorkflowExecutor.
    """
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    # Create an agent inside the subworkflow that captures kwargs
    inner_agent = _KwargsCapturingAgent(name="inner_agent")

    # Build the inner (sub) workflow with the agent
    inner_workflow = SequentialBuilder(participants=[inner_agent]).build()

    # Wrap the inner workflow in a WorkflowExecutor so it can be used as a subworkflow
    subworkflow_executor = WorkflowExecutor(workflow=inner_workflow, id="subworkflow_executor")

    # Build the outer (parent) workflow containing the subworkflow
    outer_workflow = SequentialBuilder(participants=[subworkflow_executor]).build()

    # Define kwargs that should propagate to subworkflow
    fi_kwargs = {"api_key": "secret123", "endpoint": "https://api.example.com"}

    # Run the outer workflow with kwargs
    async for event in outer_workflow.run(
        "test message for subworkflow",
        stream=True,
        function_invocation_kwargs=fi_kwargs,
    ):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # Verify that the inner agent was called
    assert len(inner_agent.captured_kwargs) >= 1, "Inner agent in subworkflow should have been invoked"

    received_kwargs = inner_agent.captured_kwargs[0]

    # Verify kwargs were propagated from parent workflow to subworkflow agent
    assert received_kwargs.get("function_invocation_kwargs") == fi_kwargs, (
        f"Expected function_invocation_kwargs={fi_kwargs}, got {received_kwargs.get('function_invocation_kwargs')}"
    )


async def test_subworkflow_tools_propagation() -> None:
    """Tools passed to a parent workflow reach agents inside a nested workflow."""
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    inner_agent = _KwargsCapturingAgent(name="inner_agent")
    inner_workflow = SequentialBuilder(participants=[inner_agent]).build()
    subworkflow_executor = WorkflowExecutor(workflow=inner_workflow, id="subworkflow_executor")
    outer_workflow = SequentialBuilder(participants=[subworkflow_executor]).build()

    def client_tool() -> str:
        return "client result"

    async for event in outer_workflow.run("test message for subworkflow", stream=True, tools=client_tool):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    assert len(inner_agent.captured_kwargs) >= 1, "Inner agent in subworkflow should have been invoked"
    received_tools = inner_agent.captured_kwargs[0].get("tools")
    assert isinstance(received_tools, list)
    assert len(received_tools) == 1
    assert isinstance(received_tools[0], FunctionTool)
    assert received_tools[0].name == "client_tool"


async def test_subworkflow_resume_tools_preserve_child_invocation_kwargs() -> None:
    """Nested workflow resume tools do not replace the child's stored invocation kwargs."""
    from agent_framework import Executor, WorkflowBuilder, WorkflowContext, handler, response_handler
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    captured_child_kwargs: list[dict[str, Any]] = []

    class RequestingExecutor(Executor):
        @handler
        async def start(self, messages: list[Message], ctx: WorkflowContext[Any, Any]) -> None:
            del messages
            await ctx.request_info("Continue?", str, request_id="child-request")

        @response_handler
        async def resume(self, request: str, response: str, ctx: WorkflowContext[Any, Any]) -> None:
            del request, response
            captured_child_kwargs.append(ctx.get_state(WORKFLOW_RUN_KWARGS_KEY, {}))
            await ctx.yield_output("child resumed")  # type: ignore[arg-type]

    child = WorkflowBuilder(start_executor=RequestingExecutor(id="child-requester")).build()
    child_executor = WorkflowExecutor(child, id="child", propagate_request=True)
    parent = WorkflowBuilder(start_executor=child_executor).build()
    function_kwargs = {"api_key": "secret"}
    client_kwargs = {"model": "test-model"}

    _ = await parent.run(
        [Message(role="user", contents=["start"])],
        function_invocation_kwargs=function_kwargs,
        client_kwargs=client_kwargs,
    )
    _ = await parent.run(responses={"child-request": "yes"}, tools=[object()])

    assert captured_child_kwargs == [
        {
            "function_invocation_kwargs": {"__global__": function_kwargs},
            "client_kwargs": {"__global__": client_kwargs},
        }
    ]


@pytest.mark.parametrize(
    "kwargs_shape", ["child-values", "wrapper-only", "legacy-wrapper-only", "empty-mapping", "empty-typed"]
)
@pytest.mark.parametrize(
    ("replace_function_kwargs", "replace_client_kwargs", "nested", "restore_checkpoint"),
    [
        (True, True, False, False),
        (True, False, False, False),
        (False, True, False, False),
        (True, True, True, False),
        (True, False, True, False),
        (False, True, True, False),
        (True, True, False, True),
        (True, False, False, True),
        (False, True, False, True),
        (False, False, False, False),
        (False, False, True, False),
        (False, False, False, True),
    ],
    ids=[
        "both",
        "function-only",
        "client-only",
        "two-level-both",
        "two-level-function-only",
        "two-level-client-only",
        "checkpoint-both",
        "checkpoint-function-only",
        "checkpoint-client-only",
        "omitted",
        "two-level-omitted",
        "checkpoint-omitted",
    ],
)
async def test_subworkflow_cancellation_replaces_child_invocation_kwargs(
    replace_function_kwargs: bool,
    replace_client_kwargs: bool,
    nested: bool,
    restore_checkpoint: bool,
    kwargs_shape: str,
) -> None:
    """Nested cancellation replaces supplied kwargs and clears a stale omitted peer channel."""
    from agent_framework import (
        Executor,
        InMemoryCheckpointStorage,
        Workflow,
        WorkflowBuilder,
        WorkflowContext,
        handler,
        response_handler,
    )
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    captured_child_kwargs: list[dict[str, Any]] = []

    class RequestingExecutor(Executor):
        @handler
        async def start(self, message: str, ctx: WorkflowContext[Any, Any]) -> None:
            del message
            await ctx.request_info("Continue?", str, request_id="child-request")

        @response_handler
        async def resume(self, request: str, response: str, ctx: WorkflowContext[Any, Any]) -> None:
            del request, response, ctx

        async def _cancel_pending_request(self, request_id: str, ctx: WorkflowContext[Any, Any]) -> None:
            del request_id
            captured_child_kwargs.append(ctx.get_state(RESOLVED_WORKFLOW_RUN_KWARGS_KEY, {}))

    storage = InMemoryCheckpointStorage()

    def build_parent() -> Workflow:
        child = WorkflowBuilder(start_executor=RequestingExecutor(id="child-requester")).build()
        child_executor = WorkflowExecutor(child, id="child", propagate_request=True)
        start_executor = (
            WorkflowExecutor(
                WorkflowBuilder(start_executor=child_executor).build(), id="middle", propagate_request=True
            )
            if nested
            else child_executor
        )
        return WorkflowBuilder(
            name="nested-cancellation", start_executor=start_executor, checkpoint_storage=storage
        ).build()

    parent = build_parent()
    old_function_kwargs = {"phase": "old"}
    old_client_kwargs = {"model": "old"}
    new_function_kwargs: WorkflowInvocationKwargs | Mapping[str, Any] = WorkflowInvocationKwargs(
        global_kwargs={"phase": "new"},
        executor_kwargs={"child": {"parent": "new"}, "child-requester": {"request": "new"}},
    )
    new_client_kwargs: WorkflowInvocationKwargs | Mapping[str, Any] = WorkflowInvocationKwargs(
        global_kwargs={"model": "new"},
        executor_kwargs={"child": {"parent": "new"}, "child-requester": {"timeout": 30}},
    )
    if kwargs_shape == "wrapper-only":
        wrapper_id = "middle" if nested else "child"
        new_function_kwargs = WorkflowInvocationKwargs(executor_kwargs={wrapper_id: {"parent": "new"}})
        new_client_kwargs = WorkflowInvocationKwargs(executor_kwargs={wrapper_id: {"parent": "new"}})
    elif kwargs_shape == "legacy-wrapper-only":
        wrapper_id = "middle" if nested else "child"
        new_function_kwargs = {wrapper_id: {"parent": "new"}}
        new_client_kwargs = {wrapper_id: {"parent": "new"}}
    elif kwargs_shape == "empty-mapping":
        new_function_kwargs = {}
        new_client_kwargs = {}
    elif kwargs_shape == "empty-typed":
        new_function_kwargs = WorkflowInvocationKwargs()
        new_client_kwargs = WorkflowInvocationKwargs()

    paused = await parent.run(
        "start",
        function_invocation_kwargs=old_function_kwargs,
        client_kwargs=old_client_kwargs,
    )
    [request] = paused.get_request_info_events()
    if restore_checkpoint:
        checkpoints = await storage.list_checkpoints(workflow_name=parent.name)
        pending_checkpoint = max(
            (checkpoint for checkpoint in checkpoints if checkpoint.pending_request_info_events),
            key=lambda checkpoint: checkpoint.timestamp,
        )
        parent = build_parent()
        _ = await parent.cancel_pending_requests(
            [request.request_id],
            checkpoint_id=pending_checkpoint.checkpoint_id,
            checkpoint_storage=storage,
            function_invocation_kwargs=new_function_kwargs if replace_function_kwargs else None,
            client_kwargs=new_client_kwargs if replace_client_kwargs else None,
        )
    else:
        _ = await parent.cancel_pending_requests(
            [request.request_id],
            function_invocation_kwargs=new_function_kwargs if replace_function_kwargs else None,
            client_kwargs=new_client_kwargs if replace_client_kwargs else None,
        )

    expected_child_kwargs: dict[str, Any] = {}
    if replace_function_kwargs:
        expected_child_kwargs["function_invocation_kwargs"] = {
            "global_kwargs": {"phase": "new"} if kwargs_shape == "child-values" else {},
            "executor_kwargs": {"child-requester": {"request": "new"}} if kwargs_shape == "child-values" else {},
        }
    if replace_client_kwargs:
        expected_child_kwargs["client_kwargs"] = {
            "global_kwargs": {"model": "new"} if kwargs_shape == "child-values" else {},
            "executor_kwargs": {"child-requester": {"timeout": 30}} if kwargs_shape == "child-values" else {},
        }
    if not replace_function_kwargs and not replace_client_kwargs:
        expected_child_kwargs = {
            "function_invocation_kwargs": {"global_kwargs": old_function_kwargs, "executor_kwargs": {}},
            "client_kwargs": {"global_kwargs": old_client_kwargs, "executor_kwargs": {}},
        }

    assert captured_child_kwargs == [expected_child_kwargs]


@pytest.mark.parametrize("kwargs_shape", ["typed", "legacy", "omitted"])
async def test_subworkflow_cancellation_kwargs_reach_downstream_agent(kwargs_shape: str) -> None:
    """Cancellation clears scoped-out kwargs before a real downstream AgentExecutor runs."""
    from agent_framework import AgentExecutor, Executor, WorkflowBuilder, WorkflowContext, handler, response_handler
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    class RequestingExecutor(Executor):
        @handler
        async def start(self, message: str, ctx: WorkflowContext[Any, list[Message]]) -> None:
            del message
            await ctx.request_info("Continue?", str, request_id="child-request")

        @response_handler
        async def resume(self, request: str, response: str, ctx: WorkflowContext[Any, list[Message]]) -> None:
            del request, response, ctx

        async def _cancel_pending_request(self, request_id: str, ctx: WorkflowContext[Any, list[Message]]) -> None:
            del request_id
            await ctx.send_message([Message("user", ["Continue after cancellation"])])

    agent = _KwargsCapturingAgent(name="downstream")
    requester = RequestingExecutor(id="child-requester")
    child = WorkflowBuilder(start_executor=requester).add_edge(requester, AgentExecutor(agent)).build()
    parent = WorkflowBuilder(start_executor=WorkflowExecutor(child, id="child", propagate_request=True)).build()
    paused = await parent.run("start", function_invocation_kwargs={"phase": "old"}, client_kwargs={"model": "old"})
    [request] = paused.get_request_info_events()
    replacement_kwargs: WorkflowInvocationKwargs | Mapping[str, Any] | None = None
    if kwargs_shape == "typed":
        replacement_kwargs = WorkflowInvocationKwargs(executor_kwargs={"child": {"parent": "new"}})
    elif kwargs_shape == "legacy":
        replacement_kwargs = {"child": {"parent": "new"}}
    await parent.cancel_pending_requests([request.request_id], function_invocation_kwargs=replacement_kwargs)
    assert agent.captured_kwargs[0].get("function_invocation_kwargs") == (
        {"phase": "old"} if kwargs_shape == "omitted" else {}
    )
    assert agent.captured_kwargs[0].get("client_kwargs") == ({"model": "old"} if kwargs_shape == "omitted" else None)


class _ApprovalKwargsAgent(_KwargsCapturingAgent):
    """Agent that requests one approval on its first run and captures kwargs on every run."""

    def __init__(self, name: str = "approval_agent") -> None:
        super().__init__(name=name)
        self._asked = False

    def run(  # type: ignore[override]
        self,
        messages: AgentRunInputs | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> Any:
        self.captured_kwargs.append(dict(kwargs))
        asked, self._asked = self._asked, True
        content = (
            Content.from_text(text="done")
            if asked
            else Content.from_function_approval_request(
                id="approval-1",
                function_call=Content.from_function_call(call_id="call-1", name="write", arguments="{}"),
            )
        )
        if stream:

            async def _stream() -> AsyncIterable[AgentResponseUpdate]:
                yield AgentResponseUpdate(contents=[content], role="assistant")

            return ResponseStream(_stream(), finalizer=AgentResponse.from_updates)

        async def _run() -> AgentResponse:
            return AgentResponse(messages=[Message("assistant", [content])])

        return _run()


@pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
@pytest.mark.parametrize("nested", [False, True], ids=["one-level", "two-level"])
@pytest.mark.parametrize(
    ("function_replacement", "client_replacement", "expected_function", "expected_client"),
    [
        ({"token": "new"}, {"token": "new"}, {"token": "new"}, {"token": "new"}),
        ({"token": "new"}, None, {"token": "new"}, None),
        (None, {"token": "new"}, None, {"token": "new"}),
        ({}, {}, {}, {}),
        (None, None, {"token": "old"}, {"token": "old"}),
    ],
    ids=["both", "function-only", "client-only", "empty", "omitted"],
)
async def test_subworkflow_response_replaces_child_invocation_kwargs(
    stream: bool,
    nested: bool,
    function_replacement: dict[str, Any] | None,
    client_replacement: dict[str, Any] | None,
    expected_function: dict[str, Any] | None,
    expected_client: dict[str, Any] | None,
) -> None:
    """An approval response resumes a nested agent with the parent's current kwargs."""
    from agent_framework import WorkflowBuilder
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    agent = _ApprovalKwargsAgent()
    wrapped = WorkflowExecutor(WorkflowBuilder(start_executor=agent).build(), id="child", propagate_request=True)
    if nested:
        wrapped = WorkflowExecutor(WorkflowBuilder(start_executor=wrapped).build(), id="middle", propagate_request=True)
    parent = WorkflowBuilder(start_executor=wrapped).build()
    paused = await parent.run(
        [Message("user", ["go"])],
        function_invocation_kwargs={"token": "old"},
        client_kwargs={"token": "old"},
    )
    [request] = paused.get_request_info_events()
    responses = {request.request_id: request.data.to_function_approval_response(True)}
    replacements: dict[str, Any] = {}
    if function_replacement is not None:
        replacements["function_invocation_kwargs"] = function_replacement
    if client_replacement is not None:
        replacements["client_kwargs"] = client_replacement

    if stream:
        async for _ in parent.run(responses=responses, stream=True, **replacements):
            pass
    else:
        await parent.run(responses=responses, **replacements)

    assert agent.captured_kwargs[1].get("function_invocation_kwargs") == expected_function
    assert agent.captured_kwargs[1].get("client_kwargs") == expected_client


@pytest.mark.parametrize("typed", [True, False], ids=["typed", "plain"])
async def test_subworkflow_response_scopes_parent_routed_kwargs_away_from_child(typed: bool) -> None:
    """Parent-sibling kwargs do not reach a same-ID child executor when a response resumes it."""
    from agent_framework import AgentExecutor, Executor, WorkflowBuilder, WorkflowContext, handler
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    class _FanOut(Executor):
        @handler
        async def fan_out(self, message: str, ctx: WorkflowContext[str]) -> None:
            await ctx.send_message(message)

    parent_agent = _KwargsCapturingAgent(name="parent_agent")
    child_agent = _ApprovalKwargsAgent(name="child_agent")
    child = WorkflowBuilder(start_executor=AgentExecutor(child_agent, id="shared")).build()
    dispatcher = _FanOut(id="dispatcher")
    parent = (
        WorkflowBuilder(start_executor=dispatcher)
        .add_fan_out_edges(
            dispatcher,
            [AgentExecutor(parent_agent, id="shared"), WorkflowExecutor(child, id="nested", propagate_request=True)],
        )
        .build()
    )
    executor_kwargs = {"shared": {"token": "parent-only"}}
    old: Mapping[str, Any] | WorkflowInvocationKwargs = (
        WorkflowInvocationKwargs(executor_kwargs=executor_kwargs) if typed else executor_kwargs
    )
    paused = await parent.run("go", function_invocation_kwargs=old)
    [request] = paused.get_request_info_events()
    new_executor_kwargs = {"shared": {"token": "new-parent-only"}}
    new: Mapping[str, Any] | WorkflowInvocationKwargs = (
        WorkflowInvocationKwargs(executor_kwargs=new_executor_kwargs) if typed else new_executor_kwargs
    )

    await parent.run(
        responses={request.request_id: request.data.to_function_approval_response(True)},
        function_invocation_kwargs=new,
    )

    assert child_agent.captured_kwargs[1].get("function_invocation_kwargs") == {}


async def test_subworkflow_response_updates_tool_credentials_for_real_agent() -> None:
    """A real Agent executes an approved tool with the credentials supplied on the response."""
    from collections.abc import Sequence

    from agent_framework import (
        Agent,
        ChatResponse,
        ChatResponseUpdate,
        FunctionInvocationContext,
        WorkflowBuilder,
        tool,
    )
    from agent_framework._clients import BaseChatClient
    from agent_framework._tools import FunctionInvocationLayer
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    tokens: list[str] = []

    @tool(name="write", approval_mode="always_require")
    def write(ctx: FunctionInvocationContext) -> str:
        tokens.append(ctx.kwargs["token"])
        return "written"

    class _ScriptedClient(FunctionInvocationLayer[Any], BaseChatClient[Any]):
        def __init__(self) -> None:
            FunctionInvocationLayer.__init__(self)
            BaseChatClient.__init__(self)
            self._calls = 0

        def _inner_get_response(
            self,
            *,
            messages: Sequence[Message],
            stream: bool,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            contents = (
                [Content.from_function_call(call_id="call-1", name="write", arguments="{}")]
                if self._calls == 0
                else [Content.from_text(text="done")]
            )
            self._calls += 1

            async def _respond() -> ChatResponse:
                return ChatResponse(messages=Message("assistant", contents))

            return _respond()

    agent = Agent(client=_ScriptedClient(), name="writer", tools=[write])
    child = WorkflowBuilder(start_executor=agent).build()
    parent = WorkflowBuilder(start_executor=WorkflowExecutor(child, id="child", propagate_request=True)).build()
    paused = await parent.run([Message("user", ["go"])], function_invocation_kwargs={"token": "admin"})
    [request] = paused.get_request_info_events()

    await parent.run(
        responses={request.request_id: request.data.to_function_approval_response(True)},
        function_invocation_kwargs={"token": "viewer"},
    )

    assert tokens == ["viewer"]


async def test_subworkflow_kwargs_accessible_via_state() -> None:
    """Test that kwargs are accessible via State within subworkflow.

    Verifies that WORKFLOW_RUN_KWARGS_KEY is populated in the subworkflow's State
    with kwargs from the parent workflow.
    """
    from typing import Never

    from agent_framework import AgentResponse, Executor, WorkflowContext, handler
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    captured_kwargs_from_state: list[dict[str, Any]] = []

    class _StateReader(Executor):
        """Executor that reads kwargs from State for verification."""

        @handler
        async def read_kwargs(self, msgs: list[Message], ctx: WorkflowContext[Never, AgentResponse]) -> None:  # type: ignore[valid-type]
            kwargs_from_state = ctx.get_state(WORKFLOW_RUN_KWARGS_KEY)
            captured_kwargs_from_state.append(kwargs_from_state or {})
            await ctx.yield_output(AgentResponse(messages=msgs))

    # Build inner workflow with State reader
    state_reader = _StateReader(id="state_reader")
    inner_workflow = SequentialBuilder(participants=[state_reader]).build()

    # Wrap as subworkflow
    subworkflow_executor = WorkflowExecutor(workflow=inner_workflow, id="subworkflow")

    # Build outer workflow
    outer_workflow = SequentialBuilder(participants=[subworkflow_executor]).build()

    # Run with kwargs
    fi_kwargs = {"my_custom_kwarg": "should_be_propagated", "another_kwarg": 42}
    async for event in outer_workflow.run(
        "test",
        stream=True,
        function_invocation_kwargs=fi_kwargs,
    ):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # Verify the state reader was invoked
    assert len(captured_kwargs_from_state) >= 1, "State reader should have been invoked"

    kwargs_in_subworkflow = captured_kwargs_from_state[0]

    assert "function_invocation_kwargs" in kwargs_in_subworkflow, (
        f"Expected 'function_invocation_kwargs' in subworkflow state, got: {kwargs_in_subworkflow}"
    )


async def test_nested_subworkflow_kwargs_propagation() -> None:
    """Test kwargs propagation through multiple levels of nested subworkflows.

    Verifies kwargs flow through 3 levels:
    - Outer workflow
      - Middle subworkflow (WorkflowExecutor)
        - Inner subworkflow (WorkflowExecutor) with agent
    """
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    # Innermost agent
    inner_agent = _KwargsCapturingAgent(name="deeply_nested_agent")

    # Build inner workflow
    inner_workflow = SequentialBuilder(participants=[inner_agent]).build()
    inner_executor = WorkflowExecutor(workflow=inner_workflow, id="inner_executor")

    # Build middle workflow containing inner
    middle_workflow = SequentialBuilder(participants=[inner_executor]).build()
    middle_executor = WorkflowExecutor(workflow=middle_workflow, id="middle_executor")

    # Build outer workflow containing middle
    outer_workflow = SequentialBuilder(participants=[middle_executor]).build()

    # Run with kwargs
    async for event in outer_workflow.run(
        "deeply nested test",
        stream=True,
        function_invocation_kwargs={"deep_kwarg": "should_reach_inner"},
    ):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # Verify inner agent was called
    assert len(inner_agent.captured_kwargs) >= 1, "Deeply nested agent should be invoked"

    received = inner_agent.captured_kwargs[0]
    assert received.get("function_invocation_kwargs") == {"deep_kwarg": "should_reach_inner"}, (
        f"Deeply nested agent should receive 'deep_kwarg'. Got: {received}"
    )


async def test_mixed_kwargs_route_through_subworkflow() -> None:
    """Mixed kwargs preserve global values and child executor-specific routing."""
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    inner_agent1 = _KwargsCapturingAgent(name="inner_agent1")
    inner_agent2 = _KwargsCapturingAgent(name="inner_agent2")
    inner_workflow = SequentialBuilder(participants=[inner_agent1, inner_agent2]).build()
    subworkflow_executor = WorkflowExecutor(workflow=inner_workflow, id="subworkflow")
    outer_workflow = SequentialBuilder(participants=[subworkflow_executor]).build()

    fi_kwargs = WorkflowInvocationKwargs(
        global_kwargs={"shared": "value", "overridden": "global"},
        executor_kwargs={"inner_agent2": {"overridden": "inner_agent2"}},
    )

    async for event in outer_workflow.run("test", stream=True, function_invocation_kwargs=fi_kwargs):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    assert inner_agent1.captured_kwargs[0].get("function_invocation_kwargs") == {
        "shared": "value",
        "overridden": "global",
    }
    assert inner_agent2.captured_kwargs[0].get("function_invocation_kwargs") == {
        "shared": "value",
        "overridden": "inner_agent2",
    }


@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
@pytest.mark.parametrize("typed", [True, False], ids=["typed", "plain"])
async def test_parent_executor_kwargs_do_not_route_to_same_id_in_subworkflow(
    kwargs_channel: str,
    typed: bool,
) -> None:
    """Parent-targeted kwargs do not cross into a child executor with the same ID."""
    from agent_framework import AgentExecutor, Executor, WorkflowBuilder, WorkflowContext, handler
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    class _FanOut(Executor):
        @handler
        async def fan_out(self, message: str, ctx: WorkflowContext[str]) -> None:
            await ctx.send_message(message)

    parent_agent = _KwargsCapturingAgent(name="parent_agent")
    child_collision = _KwargsCapturingAgent(name="child_collision")
    child_target = _KwargsCapturingAgent(name="child_target")
    child = SequentialBuilder(
        participants=[
            AgentExecutor(child_collision, id="shared"),
            AgentExecutor(child_target, id="child"),
        ]
    ).build()
    dispatcher = _FanOut(id="dispatcher")
    parent_executor = AgentExecutor(parent_agent, id="shared")
    nested_executor = WorkflowExecutor(child, id="nested")
    parent = (
        WorkflowBuilder(start_executor=dispatcher)
        .add_fan_out_edges(dispatcher, [parent_executor, nested_executor])
        .build()
    )
    executor_kwargs = {
        "shared": {"api_key": "parent-only"},
        "child": {"api_key": "child-only"},
    }
    invocation_kwargs: Mapping[str, Any] | WorkflowInvocationKwargs
    invocation_kwargs = WorkflowInvocationKwargs(executor_kwargs=executor_kwargs) if typed else executor_kwargs

    if kwargs_channel == "function_invocation_kwargs":
        await parent.run("test", function_invocation_kwargs=invocation_kwargs)
    else:
        await parent.run("test", client_kwargs=invocation_kwargs)

    assert parent_agent.captured_kwargs[0].get(kwargs_channel) == {"api_key": "parent-only"}
    assert child_collision.captured_kwargs[0].get(kwargs_channel) == ({} if typed else None)
    assert child_target.captured_kwargs[0].get(kwargs_channel) == {"api_key": "child-only"}


@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
async def test_non_mapping_parent_executor_kwargs_do_not_become_child_globals(
    kwargs_channel: str,
    caplog: "LogCaptureFixture",
) -> None:
    """Malformed parent-targeted values remain scoped to the parent graph."""
    from agent_framework import AgentExecutor, Executor, WorkflowBuilder, WorkflowContext, handler
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    class _FanOut(Executor):
        @handler
        async def fan_out(self, message: str, ctx: WorkflowContext[str]) -> None:
            await ctx.send_message(message)

    parent_agent = _KwargsCapturingAgent(name="parent")
    child_agent = _KwargsCapturingAgent(name="child")
    child = SequentialBuilder(participants=[child_agent]).build()
    dispatcher = _FanOut(id="dispatcher")
    parent_executor = AgentExecutor(parent_agent, id="parent")
    nested_executor = WorkflowExecutor(child, id="nested")
    parent = (
        WorkflowBuilder(start_executor=dispatcher)
        .add_fan_out_edges(dispatcher, [parent_executor, nested_executor])
        .build()
    )
    invocation_kwargs = {"parent": "invalid"}

    if kwargs_channel == "function_invocation_kwargs":
        await parent.run("test", function_invocation_kwargs=invocation_kwargs)
    else:
        await parent.run("test", client_kwargs=invocation_kwargs)

    assert parent_agent.captured_kwargs[0].get(kwargs_channel) is None
    assert child_agent.captured_kwargs[0].get(kwargs_channel) is None
    assert any("expected a dict for its kwargs" in record.message for record in caplog.records)


@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
@pytest.mark.parametrize("child_kwargs", [{"child_only": True}, None, "invalid"])
async def test_legacy_mixed_global_survives_parent_key_filtering(
    kwargs_channel: str,
    child_kwargs: Mapping[str, Any] | str | None,
    caplog: "LogCaptureFixture",
) -> None:
    """A legacy global slot retains its meaning after parent-targeted entries are removed."""
    from agent_framework import AgentExecutor, Executor, WorkflowBuilder, WorkflowContext, handler
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    class _FanOut(Executor):
        @handler
        async def fan_out(self, message: str, ctx: WorkflowContext[str]) -> None:
            await ctx.send_message(message)

    parent_agent = _KwargsCapturingAgent(name="parent")
    child_agent = _KwargsCapturingAgent(name="child")
    child = SequentialBuilder(participants=[child_agent]).build()
    dispatcher = _FanOut(id="dispatcher")
    parent_executor = AgentExecutor(parent_agent, id="parent")
    nested_executor = WorkflowExecutor(child, id="nested")
    parent = (
        WorkflowBuilder(start_executor=dispatcher)
        .add_fan_out_edges(dispatcher, [parent_executor, nested_executor])
        .build()
    )
    invocation_kwargs = {
        "__global__": {"shared": "global"},
        "parent": {"parent_only": True},
        "child": child_kwargs,
    }

    if kwargs_channel == "function_invocation_kwargs":
        await parent.run("test", function_invocation_kwargs=invocation_kwargs)
    else:
        await parent.run("test", client_kwargs=invocation_kwargs)

    assert parent_agent.captured_kwargs[0].get(kwargs_channel) == {
        "shared": "global",
        "parent_only": True,
    }
    if isinstance(child_kwargs, Mapping):
        assert child_agent.captured_kwargs[0].get(kwargs_channel) == {
            "shared": "global",
            "child_only": True,
        }
    elif child_kwargs is None:
        assert child_agent.captured_kwargs[0].get(kwargs_channel) == {"shared": "global"}
    else:
        assert child_agent.captured_kwargs[0].get(kwargs_channel) is None
        assert any("expected a dict for its kwargs" in record.message for record in caplog.records)


@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
async def test_transparent_subworkflow_preserves_only_its_own_parent_key(kwargs_channel: str) -> None:
    """A transparent wrapper preserves its own key without leaking unrelated parent keys."""
    from agent_framework import AgentExecutor, Executor, WorkflowBuilder, WorkflowContext, handler
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    class _FanOut(Executor):
        @handler
        async def fan_out(self, message: str, ctx: WorkflowContext[str]) -> None:
            await ctx.send_message(message)

    wrapped_agent = _KwargsCapturingAgent(name="wrapped")
    internal_collision = _KwargsCapturingAgent(name="internal_collision")
    outer_internal = _KwargsCapturingAgent(name="outer_internal")
    child = SequentialBuilder(
        participants=[
            AgentExecutor(wrapped_agent, id="wrapped"),
            AgentExecutor(internal_collision, id="internal"),
        ]
    ).build()
    dispatcher = _FanOut(id="dispatcher")
    nested_executor = WorkflowExecutor(child, id="wrapped")
    outer_internal_executor = AgentExecutor(outer_internal, id="internal")
    parent = (
        WorkflowBuilder(start_executor=dispatcher)
        .add_fan_out_edges(dispatcher, [nested_executor, outer_internal_executor])
        .build()
    )
    invocation_kwargs = {
        "wrapped": {"wrapper_only": True},
        "internal": {"outer_only": True},
    }

    if kwargs_channel == "function_invocation_kwargs":
        await parent.run("test", function_invocation_kwargs=invocation_kwargs)
    else:
        await parent.run("test", client_kwargs=invocation_kwargs)

    assert wrapped_agent.captured_kwargs[0].get(kwargs_channel) == {"wrapper_only": True}
    assert internal_collision.captured_kwargs[0].get(kwargs_channel) is None
    assert outer_internal.captured_kwargs[0].get(kwargs_channel) == {"outer_only": True}


@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
async def test_transparent_subworkflow_preserves_agent_name_alias(kwargs_channel: str) -> None:
    """A wrapper key routes through a unique child agent-name alias."""
    from agent_framework import AgentExecutor
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    wrapped_agent = _KwargsCapturingAgent(name="wrapped")
    child = SequentialBuilder(
        participants=[
            AgentExecutor(wrapped_agent, id="wrapped_executor"),
        ]
    ).build()
    parent = SequentialBuilder(
        participants=[
            WorkflowExecutor(child, id="wrapped"),
        ]
    ).build()
    invocation_kwargs = {"wrapped": {"wrapper_only": True}}

    if kwargs_channel == "function_invocation_kwargs":
        await parent.run("test", function_invocation_kwargs=invocation_kwargs)
    else:
        await parent.run("test", client_kwargs=invocation_kwargs)

    assert wrapped_agent.captured_kwargs[0].get(kwargs_channel) == {"wrapper_only": True}


@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
async def test_legacy_mixed_kwargs_route_through_subworkflow(kwargs_channel: str) -> None:
    """A child graph reclassifies preserved legacy mixed input against its executor IDs."""
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    inner1 = _KwargsCapturingAgent(name="inner1")
    inner2 = _KwargsCapturingAgent(name="inner2")
    child = SequentialBuilder(participants=[inner1, inner2]).build()
    parent = SequentialBuilder(participants=[WorkflowExecutor(child, id="subworkflow")]).build()
    invocation_kwargs = {
        "__global__": {"shared": "G", "overridden": "global"},
        "inner1": {"specific": "A", "overridden": "specific"},
    }

    if kwargs_channel == "function_invocation_kwargs":
        await parent.run("test", function_invocation_kwargs=invocation_kwargs)
    else:
        await parent.run("test", client_kwargs=invocation_kwargs)

    actual = tuple(agent.captured_kwargs[0].get(kwargs_channel) for agent in (inner1, inner2))
    assert actual == (
        {"shared": "G", "specific": "A", "overridden": "specific"},
        {"shared": "G", "overridden": "global"},
    )


@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
@pytest.mark.parametrize("typed", [True, False], ids=["typed", "plain"])
async def test_real_global_executor_collision_routes_through_subworkflow(kwargs_channel: str, typed: bool) -> None:
    """A child workflow preserves a real __global__ executor namespace."""
    from agent_framework._workflows._workflow_executor import WorkflowExecutor

    actual_global = _KwargsCapturingAgent(name="__global__")
    sibling = _KwargsCapturingAgent(name="sibling")
    child = SequentialBuilder(participants=[actual_global, sibling]).build()
    parent = SequentialBuilder(participants=[WorkflowExecutor(child, id="subworkflow")]).build()
    expected: tuple[dict[str, Any] | None, dict[str, Any] | None]
    if typed:
        invocation_kwargs: Mapping[str, Any] | WorkflowInvocationKwargs = WorkflowInvocationKwargs(
            global_kwargs={"shared": "G", "overridden": "global"},
            executor_kwargs={"__global__": {"special": "A", "overridden": "specific"}},
        )
        expected = (
            {"shared": "G", "special": "A", "overridden": "specific"},
            {"shared": "G", "overridden": "global"},
        )
    else:
        invocation_kwargs = {"__global__": {"special": "A"}}
        expected = ({"special": "A"}, None)

    if kwargs_channel == "function_invocation_kwargs":
        await parent.run("test", function_invocation_kwargs=invocation_kwargs)
    else:
        await parent.run("test", client_kwargs=invocation_kwargs)

    actual = tuple(agent.captured_kwargs[0].get(kwargs_channel) for agent in (actual_global, sibling))
    assert actual == expected


# endregion


# region Per-Executor Invocation Kwargs Tests


async def test_function_and_client_kwargs_together() -> None:
    """Both function_invocation_kwargs and client_kwargs can be provided in the same call."""
    agent1 = _KwargsCapturingAgent(name="agent1")
    agent2 = _KwargsCapturingAgent(name="agent2")
    workflow = SequentialBuilder(participants=[agent1, agent2]).build()

    fi_kwargs = {"tool_param": "tool_value"}
    ci_kwargs = {"temperature": 0.7}

    async for event in workflow.run(
        "test",
        stream=True,
        function_invocation_kwargs=fi_kwargs,
        client_kwargs=ci_kwargs,
    ):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # Both agents should receive both kwargs
    for agent in [agent1, agent2]:
        assert len(agent.captured_kwargs) >= 1
        assert agent.captured_kwargs[0].get("function_invocation_kwargs") == fi_kwargs
        assert agent.captured_kwargs[0].get("client_kwargs") == ci_kwargs


@pytest.mark.parametrize(
    ("executor_ids", "invocation_kwargs", "expected"),
    [
        (
            ("agent1", "sibling"),
            {
                "__global__": {"shared": "G", "overridden": "global"},
                "agent1": {"specific": "A", "overridden": "specific"},
            },
            (
                {"shared": "G", "specific": "A", "overridden": "specific"},
                {"shared": "G", "overridden": "global"},
            ),
        ),
        (
            ("agent1", "sibling"),
            {"__global__": "tenant-a", "agent1": {"specific": "A"}},
            (None, None),
        ),
        (
            ("agent1", "sibling"),
            {"__global__": {"tenant": "tenant-a"}, "other_option": 123},
            (
                {"__global__": {"tenant": "tenant-a"}, "other_option": 123},
                {"__global__": {"tenant": "tenant-a"}, "other_option": 123},
            ),
        ),
        (
            ("__global__", "agent1"),
            {"__global__": {"global_executor": True}, "agent1": {"agent1": True}},
            ({"global_executor": True}, {"agent1": True}),
        ),
        (
            ("__global__", "agent1"),
            {"__global__": "invalid", "agent1": {"specific": "A"}},
            (None, {"specific": "A"}),
        ),
        (
            ("__global__", "sibling"),
            WorkflowInvocationKwargs(
                global_kwargs={"shared": "G", "overridden": "global"},
                executor_kwargs={"__global__": {"special": "A", "overridden": "specific"}},
            ),
            (
                {"shared": "G", "special": "A", "overridden": "specific"},
                {"shared": "G", "overridden": "global"},
            ),
        ),
        (
            ("agent1", "sibling"),
            WorkflowInvocationKwargs(
                global_kwargs={"shared": "G"},
                executor_kwargs={"__global__": {"special": "A"}},
            ),
            ({"shared": "G"}, {"shared": "G"}),
        ),
        (
            ("__global__", "sibling"),
            {"__global__": {"special": "A"}},
            ({"special": "A"}, None),
        ),
    ],
    ids=[
        "legacy-mixed",
        "legacy-mixed-invalid-global",
        "mapping-valued-application-global",
        "real-global-plus-target",
        "malformed-real-global-plus-target",
        "typed-global-collision",
        "typed-unmatched-global-executor",
        "plain-global-collision",
    ],
)
@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
async def test_invocation_kwargs_compatibility_boundaries(
    kwargs_channel: str,
    executor_ids: tuple[str, str],
    invocation_kwargs: Mapping[str, Any] | WorkflowInvocationKwargs,
    expected: tuple[dict[str, Any] | None, dict[str, Any] | None],
    caplog: "LogCaptureFixture",
) -> None:
    """Preserve legacy boundaries while separating a real __global__ executor."""
    agents = [_KwargsCapturingAgent(name=executor_id) for executor_id in executor_ids]
    workflow = SequentialBuilder(participants=agents).build()

    if kwargs_channel == "function_invocation_kwargs":
        await workflow.run("test", function_invocation_kwargs=invocation_kwargs)
    else:
        await workflow.run("test", client_kwargs=invocation_kwargs)

    actual = tuple(agent.captured_kwargs[0].get(kwargs_channel) for agent in agents)
    assert actual == expected
    if isinstance(invocation_kwargs, Mapping) and invocation_kwargs.get("__global__") == "tenant-a":
        assert sum("expected a dict for global kwargs" in record.message for record in caplog.records) == 2
    if (
        isinstance(invocation_kwargs, Mapping)
        and executor_ids[0] == "__global__"
        and invocation_kwargs.get("__global__") == "invalid"
    ):
        matching_warnings = [
            record.message
            for record in caplog.records
            if record.levelname == "WARNING" and record.name == "agent_framework._workflows._agent_utils"
        ]
        assert matching_warnings == [
            "Executor __global__ expected a dict for its kwargs, but got <class 'str'>. Ignoring."
        ]


async def test_global_function_invocation_kwargs_flow_to_all_agents() -> None:
    """Global function_invocation_kwargs should be received by all agents in a sequential workflow."""
    agent1 = _KwargsCapturingAgent(name="agent1")
    agent2 = _KwargsCapturingAgent(name="agent2")
    workflow = SequentialBuilder(participants=[agent1, agent2]).build()

    fi_kwargs = {"tool_param": "shared_value"}

    async for event in workflow.run(
        "test",
        stream=True,
        function_invocation_kwargs=fi_kwargs,
    ):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # Both agents should receive function_invocation_kwargs
    assert len(agent1.captured_kwargs) >= 1
    assert agent1.captured_kwargs[0].get("function_invocation_kwargs") == fi_kwargs
    assert len(agent2.captured_kwargs) >= 1
    assert agent2.captured_kwargs[0].get("function_invocation_kwargs") == fi_kwargs


async def test_per_executor_function_invocation_kwargs_routes_to_correct_agent() -> None:
    """Per-executor function_invocation_kwargs should only be received by the targeted agent."""
    agent1 = _KwargsCapturingAgent(name="agent1")
    agent2 = _KwargsCapturingAgent(name="agent2")
    workflow = SequentialBuilder(participants=[agent1, agent2]).build()

    # Per-executor: keys match agent names (which are used as executor IDs)
    fi_kwargs = {
        "agent1": {"tool_param": "value_for_agent1"},
        "agent2": {"tool_param": "value_for_agent2"},
    }

    async for event in workflow.run(
        "test",
        stream=True,
        function_invocation_kwargs=fi_kwargs,
    ):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    # Each agent should receive only its own kwargs
    assert len(agent1.captured_kwargs) >= 1
    assert agent1.captured_kwargs[0].get("function_invocation_kwargs") == {"tool_param": "value_for_agent1"}
    assert len(agent2.captured_kwargs) >= 1
    assert agent2.captured_kwargs[0].get("function_invocation_kwargs") == {"tool_param": "value_for_agent2"}


@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
async def test_explicit_agent_name_routes_to_executor_id(kwargs_channel: str) -> None:
    """An explicitly executor-scoped agent name aliases its executor ID."""
    from agent_framework import AgentExecutor

    agent1 = _KwargsCapturingAgent(name="agent1")
    agent2 = _KwargsCapturingAgent(name="agent2")
    workflow = SequentialBuilder(
        participants=[
            AgentExecutor(agent1, id="executor1"),
            AgentExecutor(agent2, id="executor2"),
        ]
    ).build()
    executor_kwargs = {
        "agent1": {"api_key": "agent1-only"},
        "agent2": {"api_key": "agent2-only"},
    }
    invocation_kwargs = WorkflowInvocationKwargs(executor_kwargs=executor_kwargs)

    if kwargs_channel == "function_invocation_kwargs":
        await workflow.run("test", function_invocation_kwargs=invocation_kwargs)
    else:
        await workflow.run("test", client_kwargs=invocation_kwargs)

    assert agent1.captured_kwargs[0].get(kwargs_channel) == {"api_key": "agent1-only"}
    assert agent2.captured_kwargs[0].get(kwargs_channel) == {"api_key": "agent2-only"}


@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
async def test_plain_agent_name_key_remains_global_with_explicit_executor_id(kwargs_channel: str) -> None:
    """A plain application kwarg matching an agent name does not trigger executor routing."""
    from agent_framework import AgentExecutor

    agent1 = _KwargsCapturingAgent(name="agent1")
    agent2 = _KwargsCapturingAgent(name="agent2")
    workflow = SequentialBuilder(
        participants=[
            AgentExecutor(agent1, id="executor1"),
            AgentExecutor(agent2, id="executor2"),
        ]
    ).build()
    invocation_kwargs = {"agent1": {"api_key": "shared"}}

    if kwargs_channel == "function_invocation_kwargs":
        await workflow.run("test", function_invocation_kwargs=invocation_kwargs)
    else:
        await workflow.run("test", client_kwargs=invocation_kwargs)

    assert agent1.captured_kwargs[0].get(kwargs_channel) == invocation_kwargs
    assert agent2.captured_kwargs[0].get(kwargs_channel) == invocation_kwargs


@pytest.mark.parametrize("kwargs_channel", ["function_invocation_kwargs", "client_kwargs"])
async def test_explicit_global_agent_name_alias_targets_executor(kwargs_channel: str) -> None:
    """An agent named __global__ can be explicitly targeted through a different executor ID."""
    from agent_framework import AgentExecutor

    global_agent = _KwargsCapturingAgent(name="__global__")
    sibling = _KwargsCapturingAgent(name="sibling")
    workflow = SequentialBuilder(
        participants=[
            AgentExecutor(global_agent, id="global_agent"),
            sibling,
        ]
    ).build()
    invocation_kwargs = WorkflowInvocationKwargs(executor_kwargs={"__global__": {"targeted": True}})

    if kwargs_channel == "function_invocation_kwargs":
        await workflow.run("test", function_invocation_kwargs=invocation_kwargs)
    else:
        await workflow.run("test", client_kwargs=invocation_kwargs)

    assert global_agent.captured_kwargs[0].get(kwargs_channel) == {"targeted": True}
    assert sibling.captured_kwargs[0].get(kwargs_channel) == {}


async def test_global_and_per_executor_function_invocation_kwargs_are_merged() -> None:
    """Global function kwargs are merged with executor-specific overrides."""
    agent1 = _KwargsCapturingAgent(name="agent1")
    agent2 = _KwargsCapturingAgent(name="agent2")
    workflow = SequentialBuilder(participants=[agent1, agent2]).build()

    fi_kwargs = WorkflowInvocationKwargs(
        global_kwargs={"shared": "value", "overridden": "global"},
        executor_kwargs={
            "agent1": {"overridden": "agent1"},
            "agent2": {"agent_only": True},
        },
    )

    async for event in workflow.run("test", stream=True, function_invocation_kwargs=fi_kwargs):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    assert agent1.captured_kwargs[0].get("function_invocation_kwargs") == {
        "shared": "value",
        "overridden": "agent1",
    }
    assert agent2.captured_kwargs[0].get("function_invocation_kwargs") == {
        "shared": "value",
        "overridden": "global",
        "agent_only": True,
    }


async def test_per_executor_kwargs_unmatched_agent_gets_none() -> None:
    """An agent not targeted in per-executor kwargs should receive None for that kwarg."""
    agent1 = _KwargsCapturingAgent(name="agent1")
    agent2 = _KwargsCapturingAgent(name="agent2")
    workflow = SequentialBuilder(participants=[agent1, agent2]).build()

    # Only agent1 is targeted
    fi_kwargs = {"agent1": {"tool_param": "only_for_agent1"}}

    async for event in workflow.run(
        "test",
        stream=True,
        function_invocation_kwargs=fi_kwargs,
    ):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    assert len(agent1.captured_kwargs) >= 1
    assert agent1.captured_kwargs[0].get("function_invocation_kwargs") == {"tool_param": "only_for_agent1"}
    assert len(agent2.captured_kwargs) >= 1
    assert agent2.captured_kwargs[0].get("function_invocation_kwargs") is None


async def test_global_client_kwargs_flow_to_all_agents() -> None:
    """Global client_kwargs should be received by all agents."""
    agent1 = _KwargsCapturingAgent(name="agent1")
    agent2 = _KwargsCapturingAgent(name="agent2")
    workflow = SequentialBuilder(participants=[agent1, agent2]).build()

    ci_kwargs = {"temperature": 0.5}

    async for event in workflow.run(
        "test",
        stream=True,
        client_kwargs=ci_kwargs,
    ):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    assert len(agent1.captured_kwargs) >= 1
    assert agent1.captured_kwargs[0].get("client_kwargs") == ci_kwargs
    assert len(agent2.captured_kwargs) >= 1
    assert agent2.captured_kwargs[0].get("client_kwargs") == ci_kwargs


async def test_per_executor_client_kwargs_routes_correctly() -> None:
    """Per-executor client_kwargs should only be received by the targeted agent."""
    agent1 = _KwargsCapturingAgent(name="agent1")
    agent2 = _KwargsCapturingAgent(name="agent2")
    workflow = SequentialBuilder(participants=[agent1, agent2]).build()

    ci_kwargs = {
        "agent1": {"temperature": 0.1},
        "agent2": {"temperature": 0.9},
    }

    async for event in workflow.run(
        "test",
        stream=True,
        client_kwargs=ci_kwargs,
    ):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    assert len(agent1.captured_kwargs) >= 1
    assert agent1.captured_kwargs[0].get("client_kwargs") == {"temperature": 0.1}
    assert len(agent2.captured_kwargs) >= 1
    assert agent2.captured_kwargs[0].get("client_kwargs") == {"temperature": 0.9}


async def test_global_and_per_executor_client_kwargs_are_merged() -> None:
    """Global client kwargs are merged with executor-specific overrides."""
    agent1 = _KwargsCapturingAgent(name="agent1")
    agent2 = _KwargsCapturingAgent(name="agent2")
    workflow = SequentialBuilder(participants=[agent1, agent2]).build()

    ci_kwargs = WorkflowInvocationKwargs(
        global_kwargs={"shared": "value", "overridden": "global"},
        executor_kwargs={
            "agent1": {"overridden": "agent1"},
            "agent2": {"agent_only": True},
        },
    )

    async for event in workflow.run("test", stream=True, client_kwargs=ci_kwargs):
        if event.type == "status" and event.state == WorkflowRunState.IDLE:
            break

    assert agent1.captured_kwargs[0].get("client_kwargs") == {
        "shared": "value",
        "overridden": "agent1",
    }
    assert agent2.captured_kwargs[0].get("client_kwargs") == {
        "shared": "value",
        "overridden": "global",
        "agent_only": True,
    }


async def test_resolve_invocation_kwargs_logs_per_executor(caplog: "LogCaptureFixture") -> None:
    """Workflow._resolve_invocation_kwargs logs info when per-executor format is detected."""
    import logging

    agent = _KwargsCapturingAgent(name="agent1")
    workflow = SequentialBuilder(participants=[agent]).build()

    with caplog.at_level(logging.INFO):
        async for event in workflow.run(
            "test",
            stream=True,
            function_invocation_kwargs={"agent1": {"key": "val"}},
        ):
            if event.type == "status" and event.state == WorkflowRunState.IDLE:
                break

    per_executor_logs = [r for r in caplog.records if "per-executor" in r.message.lower()]
    assert len(per_executor_logs) >= 1


async def test_resolve_invocation_kwargs_logs_global(caplog: "LogCaptureFixture") -> None:
    """Workflow._resolve_invocation_kwargs logs info when global format is detected."""
    import logging

    agent = _KwargsCapturingAgent(name="agent1")
    workflow = SequentialBuilder(participants=[agent]).build()

    with caplog.at_level(logging.INFO):
        async for event in workflow.run(
            "test",
            stream=True,
            function_invocation_kwargs={"tool_key": "tool_val"},
        ):
            if event.type == "status" and event.state == WorkflowRunState.IDLE:
                break

    global_logs = [r for r in caplog.records if "global kwargs" in r.message.lower()]
    assert len(global_logs) >= 1


async def test_empty_function_invocation_kwargs_clears_previous() -> None:
    """Passing function_invocation_kwargs={} should clear previously stored kwargs on a new run."""
    agent = _KwargsCapturingAgent(name="clearing_agent")
    workflow = SequentialBuilder(participants=[agent]).build()

    # First run: provide kwargs
    await workflow.run(
        "first",
        function_invocation_kwargs={"key": "value"},
    )

    assert len(agent.captured_kwargs) >= 1
    assert agent.captured_kwargs[0].get("function_invocation_kwargs") == {"key": "value"}

    # Second run: pass empty dict to explicitly clear
    await workflow.run(
        "second",
        function_invocation_kwargs={},
    )

    # Agent should receive None because the empty dict resolves to an empty
    # __global__ entry which is treated as "no kwargs" for each executor.
    assert len(agent.captured_kwargs) >= 2
    assert agent.captured_kwargs[-1].get("function_invocation_kwargs") == {}


async def test_empty_client_kwargs_clears_previous() -> None:
    """Passing client_kwargs={} should clear previously stored kwargs on a new run."""
    agent = _KwargsCapturingAgent(name="clearing_agent")
    workflow = SequentialBuilder(participants=[agent]).build()

    # First run: provide kwargs
    await workflow.run(
        "first",
        client_kwargs={"temperature": 0.5},
    )

    assert len(agent.captured_kwargs) >= 1
    assert agent.captured_kwargs[0].get("client_kwargs") == {"temperature": 0.5}

    # Second run: pass empty dict to explicitly clear
    await workflow.run(
        "second",
        client_kwargs={},
    )

    assert len(agent.captured_kwargs) >= 2
    assert agent.captured_kwargs[-1].get("client_kwargs") == {}


# endregion
