# Copyright (c) Microsoft. All rights reserved.

import asyncio
import contextlib
import gc
import logging
import tempfile
import threading
from collections.abc import AsyncIterable, Awaitable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast, overload
from uuid import uuid4

import pytest

from agent_framework import (
    AgentExecutor,
    AgentResponse,
    AgentResponseUpdate,
    AgentRunInputs,
    AgentSession,
    BaseAgent,
    Case,
    Content,
    Default,
    Executor,
    FileCheckpointStorage,
    FunctionExecutor,
    InMemoryCheckpointStorage,
    InProcRunnerContext,
    Message,
    ResponseStream,
    WorkflowBuilder,
    WorkflowCheckpoint,
    WorkflowCheckpointException,
    WorkflowContext,
    WorkflowConvergenceException,
    WorkflowEvent,
    WorkflowException,
    WorkflowMessage,
    WorkflowRunResult,
    WorkflowRunState,
    handler,
    response_handler,
)
from agent_framework._workflows._const import EXECUTOR_STATE_KEY, WORKFLOW_RUN_KWARGS_KEY


@dataclass
class NumberMessage:
    """A mock message for testing purposes."""

    data: int


class IncrementExecutor(Executor):
    """An executor that increments message data by a specified amount for testing purposes."""

    def __init__(self, id: str, *, limit: int = 10, increment: int = 1) -> None:
        super().__init__(id=id)
        self.limit = limit
        self.increment = increment

    @handler
    async def mock_handler(self, message: NumberMessage, ctx: WorkflowContext[NumberMessage, int]) -> None:
        if message.data < self.limit:
            await ctx.send_message(NumberMessage(data=message.data + self.increment))
        else:
            await ctx.yield_output(message.data)


class AggregatorExecutor(Executor):
    """A mock executor that aggregates results from multiple executors."""

    @handler
    async def mock_handler(self, messages: list[NumberMessage], ctx: WorkflowContext[Any, int]) -> None:
        # This mock simply returns the sum of the data
        await ctx.yield_output(sum(msg.data for msg in messages))


@dataclass
class MockRequest:
    """A mock request message for testing purposes."""

    request_id: str = field(default_factory=lambda: str(uuid4()))
    prompt: str = ""


@dataclass
class ApprovalMessage:
    """A mock message for approval requests."""

    approved: bool


class MockExecutorRequestApproval(Executor):
    """A mock executor that simulates a request for approval."""

    @handler
    async def mock_handler_a(self, message: NumberMessage, ctx: WorkflowContext) -> None:
        """A mock handler that requests approval."""
        ctx.set_state(self.id, message.data)
        await ctx.request_info(MockRequest(prompt="Mock approval request"), ApprovalMessage)

    @response_handler
    async def mock_handler_b(
        self,
        original_request: MockRequest,
        response: ApprovalMessage,
        ctx: WorkflowContext[NumberMessage, int],
    ) -> None:
        """A mock handler that processes the approval response."""
        data = ctx.get_state(self.id)
        assert isinstance(data, int)
        if response.approved:
            await ctx.yield_output(data)
        else:
            await ctx.send_message(NumberMessage(data=data))


def test_coerce_request_info_response_converts_content() -> None:
    """Request responses should use the shared Content conversion path."""
    from agent_framework._workflows._workflow import _coerce_request_info_response

    response = _coerce_request_info_response("hello", Content, "content")

    assert isinstance(response, Content)
    assert response.text == "hello"


def test_coerce_request_info_response_rejects_mismatched_type() -> None:
    """Request responses that cannot be validated should report their request ID."""
    from agent_framework._workflows._workflow import _coerce_request_info_response

    with pytest.raises(ValueError, match="Response type mismatch for request ID typed"):
        _coerce_request_info_response("not-an-int", int, "typed")


async def test_public_stream_close_immediately_drains_live_executor_without_gc() -> None:
    started, cancelled, closed, release = (asyncio.Event() for _ in range(4))
    cleanup: list[str] = []

    class SuspendedExecutor(Executor):
        @handler
        async def execute_live(self, message: str, ctx: WorkflowContext[str, str]) -> None:
            started.set()
            try:
                await ctx.yield_output(message)
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            finally:
                cleanup.append("closed")
                closed.set()

    workflow = WorkflowBuilder(start_executor=SuspendedExecutor(id="live")).build()
    stream = workflow.run("visible", stream=True)
    try:
        async for event in stream:
            if event.type == "output":
                break
        assert started.is_set() and not closed.is_set()
        await asyncio.wait_for(stream.close(), timeout=1)
        assert cancelled.is_set() and closed.is_set()
        assert cleanup == ["closed"]
        await stream.close()
        assert cleanup == ["closed"]
    finally:
        release.set()
        await stream.close()


@pytest.mark.parametrize("fail", [False, True])
async def test_owned_workflow_iterators_preserve_completion_and_original_failure(fail: bool) -> None:
    cleanup: list[str] = []
    failure = RuntimeError("original executor failure")

    class FinishingExecutor(Executor):
        @handler
        async def execute_live(self, message: str, ctx: WorkflowContext[str, str]) -> None:
            try:
                await ctx.yield_output(message)
                if fail:
                    raise failure
            finally:
                cleanup.append("closed")

    workflow = WorkflowBuilder(start_executor=FinishingExecutor(id="finish")).build()
    stream = workflow.run("visible", stream=True)
    if fail:
        with pytest.raises(RuntimeError, match="original executor failure") as raised:
            await stream.get_final_response()
        assert raised.value is failure
    else:
        result = await stream.get_final_response()
        assert result.get_outputs() == ["visible"]
        assert result.get_final_state() == WorkflowRunState.IDLE
    await stream.close()
    assert cleanup == ["closed"]


async def test_cancelled_workflow_consumer_drains_owned_executor_before_returning() -> None:
    started, stopped, release = (asyncio.Event() for _ in range(3))

    class SuspendedExecutor(Executor):
        @handler
        async def execute_live(self, message: str, ctx: WorkflowContext[str, str]) -> None:
            started.set()
            try:
                await release.wait()
                await ctx.yield_output(message)
            finally:
                stopped.set()

    workflow = WorkflowBuilder(start_executor=SuspendedExecutor(id="live")).build()
    stream = workflow.run("never emitted", stream=True)
    consumer = asyncio.create_task(stream.get_final_response())
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert stopped.is_set()
    finally:
        release.set()
        if not consumer.done():
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
        await stream.close()


async def test_fresh_message_while_pending_advances_state_without_abandoning_requests(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A fresh message while a request is pending is allowed but hazardous.

    A fresh ``message`` does NOT abandon the pending request - it can still be answered
    later - but the new run advances executor state, so a response for the earlier request
    applies to a workflow that has moved on. The run is allowed and a warning is emitted.
    """
    executor = MockExecutorRequestApproval(id="approver")
    workflow = WorkflowBuilder(start_executor=executor).build()

    # Turn 1: request approval for data=1 -> workflow idles with a pending request.
    result1 = await workflow.run(NumberMessage(data=1))
    assert result1.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
    original_request_id = result1.get_request_info_events()[0].request_id

    # Turn 2: a fresh message for data=2 while the first request is still pending. This is
    # allowed but warns, and advances the executor's stored state from 1 to 2.
    with caplog.at_level(logging.WARNING):
        result2 = await workflow.run(NumberMessage(data=2))
    assert "request_info event(s) are still pending" in caplog.text
    assert "a fresh message" in caplog.text
    assert result2.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS

    # Turn 3: the ORIGINAL request is still answerable, proving the fresh message did not
    # abandon it. But because the executor state moved on to 2, the response applies to the
    # moved-on state and yields 2, not the original 1.
    result3 = await workflow.run(responses={original_request_id: ApprovalMessage(approved=True)})
    assert result3.get_outputs() == [2]


async def test_workflow_run_streaming() -> None:
    """Test the workflow run stream."""
    executor_a = IncrementExecutor(id="executor_a")
    executor_b = IncrementExecutor(id="executor_b")

    workflow = (
        WorkflowBuilder(start_executor=executor_a)
        .add_edge(executor_a, executor_b)
        .add_edge(executor_b, executor_a)
        .build()
    )

    result: int | None = None
    async for event in workflow.run(NumberMessage(data=0), stream=True):
        assert isinstance(event, WorkflowEvent)
        if event.type == "output":
            result = event.data

    assert result is not None and result == 10


async def test_workflow_run_stream_not_completed():
    """Test the workflow run stream."""
    executor_a = IncrementExecutor(id="executor_a")
    executor_b = IncrementExecutor(id="executor_b")

    workflow = (
        WorkflowBuilder(max_iterations=5, start_executor=executor_a)
        .add_edge(executor_a, executor_b)
        .add_edge(executor_b, executor_a)
        .build()
    )

    with pytest.raises(WorkflowConvergenceException):
        async for _ in workflow.run(NumberMessage(data=0), stream=True):
            pass


async def test_workflow_run():
    """Test the workflow run."""
    executor_a = IncrementExecutor(id="executor_a")
    executor_b = IncrementExecutor(id="executor_b")

    workflow = (
        WorkflowBuilder(start_executor=executor_a)
        .add_edge(executor_a, executor_b)
        .add_edge(executor_b, executor_a)
        .build()
    )

    events = await workflow.run(NumberMessage(data=0))
    assert events.get_final_state() == WorkflowRunState.IDLE
    outputs = events.get_outputs()
    assert outputs[0] == 10


async def test_workflow_run_not_completed():
    """Test the workflow run."""
    executor_a = IncrementExecutor(id="executor_a")
    executor_b = IncrementExecutor(id="executor_b")

    workflow = (
        WorkflowBuilder(max_iterations=5, start_executor=executor_a)
        .add_edge(executor_a, executor_b)
        .add_edge(executor_b, executor_a)
        .build()
    )

    with pytest.raises(WorkflowConvergenceException):
        await workflow.run(NumberMessage(data=0))


async def test_fan_out():
    """Test a fan-out workflow."""
    executor_a = IncrementExecutor(id="executor_a")
    executor_b = IncrementExecutor(id="executor_b", limit=1)
    executor_c = IncrementExecutor(id="executor_c", limit=2)  # This executor will not complete the workflow

    workflow = (
        WorkflowBuilder(start_executor=executor_a).add_fan_out_edges(executor_a, [executor_b, executor_c]).build()
    )

    events = await workflow.run(NumberMessage(data=0))

    # Each executor will emit two events: executor_invoked (type='executor_invoked')
    # and executor_completed (type='executor_completed')
    # executor_b will also emit an output event (type='output')
    # Each superstep will emit a started event (type='started') and status event (type='status')
    # Superstep 1 runs the start executor (executor_a) on the seeded input; the workflow then
    # takes two more supersteps because executor_c sends one more message after executor_b completes.
    assert len(events) == 13

    assert events.get_final_state() == WorkflowRunState.IDLE
    outputs = events.get_outputs()
    assert outputs[0] == 1


async def test_fan_out_multiple_completed_events():
    """Test a fan-out workflow with multiple completed events."""
    executor_a = IncrementExecutor(id="executor_a")
    executor_b = IncrementExecutor(id="executor_b", limit=1)
    executor_c = IncrementExecutor(id="executor_c", limit=1)

    workflow = (
        WorkflowBuilder(start_executor=executor_a).add_fan_out_edges(executor_a, [executor_b, executor_c]).build()
    )

    events = await workflow.run(NumberMessage(data=0))

    # Each executor will emit two events: executor_invoked (type='executor_invoked')
    # and executor_completed (type='executor_completed')
    # executor_b and executor_c will also emit an output event (type='output')
    # Each superstep will emit a started event (type='started') and status event (type='status')
    # Superstep 1 runs the start executor (executor_a) on the seeded input; superstep 2 runs
    # executor_b and executor_c, after which the workflow converges.
    assert len(events) == 12

    # Multiple outputs are expected from both executors
    outputs = events.get_outputs()
    assert len(outputs) == 2


async def test_fan_in():
    """Test a fan-in workflow."""
    executor_a = IncrementExecutor(id="executor_a")
    executor_b = IncrementExecutor(id="executor_b")
    executor_c = IncrementExecutor(id="executor_c")
    aggregator = AggregatorExecutor(id="aggregator")

    workflow = (
        WorkflowBuilder(start_executor=executor_a)
        .add_fan_out_edges(executor_a, [executor_b, executor_c])
        .add_fan_in_edges([executor_b, executor_c], aggregator)
        .build()
    )

    events = await workflow.run(NumberMessage(data=0))

    # Each executor will emit two events: executor_invoked (type='executor_invoked')
    # and executor_completed (type='executor_completed')
    # aggregator will also emit an output event (type='output')
    # Each superstep will emit a started event (type='started') and status event (type='status')
    # Superstep 1 runs the start executor (executor_a) on the seeded input, superstep 2 runs the
    # fan-out targets, and superstep 3 runs the aggregator.
    assert len(events) == 15

    assert events.get_final_state() == WorkflowRunState.IDLE
    outputs = events.get_outputs()
    assert outputs[0] == 4  # executor_a(0->1), both executor_b and executor_c(1->2), aggregator(2+2=4)


@pytest.fixture
def simple_executor() -> Executor:
    class SimpleExecutor(Executor):
        @handler
        async def handle_message(self, message: str, context: WorkflowContext) -> None:
            pass

    return SimpleExecutor(id="test_executor")


async def test_workflow_with_checkpointing_enabled(simple_executor: Executor):
    """Test that a workflow can be built with checkpointing enabled."""
    with tempfile.TemporaryDirectory() as temp_dir:
        storage = FileCheckpointStorage(temp_dir)

        # Build workflow with checkpointing - should not raise any errors
        workflow = (
            WorkflowBuilder(start_executor=simple_executor, checkpoint_storage=storage)
            .add_edge(simple_executor, simple_executor)  # Self-loop to satisfy graph requirements
            .build()
        )

        # Verify workflow was created and can run
        test_message = WorkflowMessage(data="test message", source_id="test", target_id=None)
        result = await workflow.run(test_message)
        assert result is not None


async def test_run_with_unhandled_input_type_raises(simple_executor: Executor):
    """Running with an input the start executor cannot handle must fail loudly, not silently drop it."""
    workflow = WorkflowBuilder(start_executor=simple_executor).build()

    # simple_executor only handles str; an int is not routable to it.
    with pytest.raises(RuntimeError, match="cannot handle input of type 'int'"):
        await workflow.run(42)


async def test_run_unwraps_workflow_message_input(simple_executor: Executor):
    """A WorkflowMessage passed to run() is unwrapped (not double-wrapped) so its data reaches the handler."""
    # simple_executor handles str; passing WorkflowMessage(data=<str>) must not be dropped as a type
    # mismatch. Without unwrapping, the start executor would receive a WorkflowMessage (not a str) and
    # the input would be silently dropped by the internal edge runner.
    workflow = WorkflowBuilder(start_executor=simple_executor).build()

    result = await workflow.run(WorkflowMessage(data="wrapped", source_id="test", target_id=None))
    assert result.get_final_state() == WorkflowRunState.IDLE


async def test_workflow_checkpointing_not_enabled_for_external_restore(
    simple_executor: Executor,
):
    """Test that external checkpoint restoration fails when workflow doesn't support checkpointing."""
    # Build workflow WITHOUT checkpointing
    workflow = (
        WorkflowBuilder(start_executor=simple_executor)
        .add_edge(simple_executor, simple_executor)  # Self-loop to satisfy graph requirements
        .build()
    )

    # Attempt to restore from checkpoint without providing external storage should fail
    try:
        [event async for event in workflow.run(checkpoint_id="fake-checkpoint-id", stream=True)]
        raise AssertionError("Expected ValueError to be raised")
    except ValueError as e:
        assert "Cannot restore from checkpoint" in str(e)
        assert "either provide checkpoint_storage parameter" in str(e)


async def test_workflow_run_stream_from_checkpoint_no_checkpointing_enabled(
    simple_executor: Executor,
):
    # Build workflow WITHOUT checkpointing
    workflow = (
        WorkflowBuilder(start_executor=simple_executor)
        .add_edge(simple_executor, simple_executor)  # Self-loop to satisfy graph requirements
        .build()
    )

    # Attempt to run from checkpoint should fail
    try:
        async for _ in workflow.run(checkpoint_id="fake_checkpoint_id", stream=True):
            pass
        raise AssertionError("Expected ValueError to be raised")
    except ValueError as e:
        assert "Cannot restore from checkpoint" in str(e)
        assert "either provide checkpoint_storage parameter" in str(e)


async def test_workflow_run_stream_from_checkpoint_invalid_checkpoint(
    simple_executor: Executor,
):
    """Test that attempting to restore from a non-existent checkpoint fails appropriately."""
    with tempfile.TemporaryDirectory() as temp_dir:
        storage = FileCheckpointStorage(temp_dir)

        # Build workflow with checkpointing
        workflow = (
            WorkflowBuilder(start_executor=simple_executor, checkpoint_storage=storage)
            .add_edge(simple_executor, simple_executor)  # Self-loop to satisfy graph requirements
            .build()
        )

        # Attempt to run from non-existent checkpoint should fail
        with pytest.raises(WorkflowCheckpointException, match="No checkpoint found with ID nonexistent_checkpoint_id"):
            async for _ in workflow.run(checkpoint_id="nonexistent_checkpoint_id", stream=True):
                pass


async def test_workflow_run_stream_from_checkpoint_with_external_storage(
    simple_executor: Executor,
):
    """Test that external checkpoint storage can be provided for restoration."""
    with tempfile.TemporaryDirectory() as temp_dir:
        storage = FileCheckpointStorage(temp_dir)

        # Create a test checkpoint manually in storage
        from agent_framework import WorkflowCheckpoint

        test_checkpoint = WorkflowCheckpoint(
            workflow_name="test-workflow",
            graph_signature_hash="test-graph-signature",
            previous_checkpoint_id=None,
            messages={},
            state={},
            iteration_count=0,
        )
        checkpoint_id = await storage.save(test_checkpoint)

        # Create a workflow WITHOUT checkpointing
        workflow_without_checkpointing = (
            WorkflowBuilder(start_executor=simple_executor).add_edge(simple_executor, simple_executor).build()
        )

        # Resume from checkpoint using external storage parameter
        try:
            events: list[WorkflowEvent] = []
            async for event in workflow_without_checkpointing.run(
                checkpoint_id=checkpoint_id, checkpoint_storage=storage, stream=True
            ):
                events.append(event)
                if len(events) >= 2:  # Limit to avoid infinite loops
                    break
        except Exception:
            # Expected since we have minimal setup, but method should accept the parameters
            pass


async def test_workflow_run_from_checkpoint_non_streaming(simple_executor: Executor):
    """Test the non-streaming run_from_checkpoint method."""
    with tempfile.TemporaryDirectory() as temp_dir:
        storage = FileCheckpointStorage(temp_dir)

        # Build workflow with checkpointing
        workflow = (
            WorkflowBuilder(start_executor=simple_executor, checkpoint_storage=storage)
            .add_edge(simple_executor, simple_executor)
            .build()
        )

        # Create a test checkpoint manually in storage
        from agent_framework import WorkflowCheckpoint

        test_checkpoint = WorkflowCheckpoint(
            workflow_name=workflow.name,
            graph_signature_hash=workflow.graph_signature_hash,
            previous_checkpoint_id=None,
            messages={},
            state={},
            iteration_count=0,
        )
        checkpoint_id = await storage.save(test_checkpoint)

        # Test non-streaming run method with checkpoint_id
        result = await workflow.run(checkpoint_id=checkpoint_id)
        assert isinstance(result, list)  # Should return WorkflowRunResult which extends list
        assert hasattr(result, "get_outputs")  # Should have WorkflowRunResult methods


async def test_workflow_run_stream_from_checkpoint_with_responses(
    simple_executor: Executor,
):
    """Test that workflow can be resumed from checkpoint with pending request_info events."""
    with tempfile.TemporaryDirectory() as temp_dir:
        storage = FileCheckpointStorage(temp_dir)

        # Build workflow with checkpointing
        workflow = (
            WorkflowBuilder(start_executor=simple_executor, checkpoint_storage=storage)
            .add_edge(simple_executor, simple_executor)
            .build()
        )

        # Create a test checkpoint manually in storage
        from agent_framework import WorkflowCheckpoint

        test_checkpoint = WorkflowCheckpoint(
            workflow_name=workflow.name,
            graph_signature_hash=workflow.graph_signature_hash,
            messages={},
            state={},
            pending_request_info_events={
                "request_123": WorkflowEvent.request_info(
                    request_id="request_123",
                    source_executor_id=simple_executor.id,
                    request_data="Mock",
                    response_type=str,
                ),
            },
            iteration_count=0,
        )
        checkpoint_id = await storage.save(test_checkpoint)

        # Resume from checkpoint - pending request events should be emitted
        events: list[WorkflowEvent] = []
        async for event in workflow.run(checkpoint_id=checkpoint_id, stream=True):
            events.append(event)

        # Verify that the pending request event was emitted
        assert next(event for event in events if event.type == "request_info" and event.request_id == "request_123")

        assert len(events) > 0  # Just ensure we processed some events


async def test_cancel_pending_requests_restores_checkpoint_before_cancellation() -> None:
    """Cold cancellation restores persisted pending state before removing the request."""
    storage = InMemoryCheckpointStorage()

    def build_workflow() -> Any:
        return WorkflowBuilder(
            name="cold-core-cancellation",
            start_executor=MockExecutorRequestApproval(id="approver"),
            checkpoint_storage=storage,
        ).build()

    first_workflow = build_workflow()
    paused = await first_workflow.run(NumberMessage(data=7))
    [request] = paused.get_request_info_events()
    checkpoints = await storage.list_checkpoints(workflow_name=first_workflow.name)
    pending_checkpoints = [checkpoint for checkpoint in checkpoints if checkpoint.pending_request_info_events]
    assert pending_checkpoints
    checkpoint_id = max(pending_checkpoints, key=lambda checkpoint: checkpoint.timestamp).checkpoint_id

    fresh_workflow = build_workflow()
    cancelled = await fresh_workflow.cancel_pending_requests(
        [request.request_id],
        checkpoint_id=checkpoint_id,
        checkpoint_storage=storage,
    )

    assert cancelled.get_request_info_events() == []
    assert cancelled.get_final_state() is WorkflowRunState.IDLE


@dataclass
class StateTrackingMessage:
    """A message that tracks state for testing context reset behavior."""

    data: str
    run_id: str


class StateTrackingExecutor(Executor):
    """An executor that tracks state in workflow state to test context reset behavior."""

    @handler
    async def handle_message(
        self,
        message: StateTrackingMessage,
        ctx: WorkflowContext[StateTrackingMessage, list[str]],
    ) -> None:
        """Handle the message and track it in workflow state."""
        # Get existing messages from workflow state
        existing_messages: list[str] = ctx.get_state("processed_messages") or []

        # Record this message
        message_record = f"{message.run_id}:{message.data}"
        existing_messages.append(message_record)  # type: ignore

        # Update workflow state
        ctx.set_state("processed_messages", existing_messages)

        # Yield output
        await ctx.yield_output(existing_messages.copy())  # type: ignore


async def test_workflow_multiple_runs_preserve_state():
    """Test that running the same workflow instance multiple times preserves shared state.

    State preservation is the new default - calling ``Workflow.run`` repeatedly
    on the same instance behaves like a chat agent maintaining memory across
    turns. Callers that want fresh state should rebuild the Workflow.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        storage = FileCheckpointStorage(temp_dir)

        # Create executor that tracks state in workflow state
        state_executor = StateTrackingExecutor(id="state_executor")

        # Build workflow with checkpointing
        workflow = (
            WorkflowBuilder(start_executor=state_executor, checkpoint_storage=storage)
            .add_edge(state_executor, state_executor)  # Self-loop to satisfy graph requirements
            .build()
        )

        # Run 1: Single record from run 1
        result1 = await workflow.run(StateTrackingMessage(data="message1", run_id="run1"))
        assert result1.get_final_state() == WorkflowRunState.IDLE
        outputs1 = result1.get_outputs()
        assert outputs1[0] == ["run1:message1"]

        # Run 2: State from run 1 persists; run 2's record appends.
        result2 = await workflow.run(StateTrackingMessage(data="message2", run_id="run2"))
        assert result2.get_final_state() == WorkflowRunState.IDLE
        outputs2 = result2.get_outputs()
        assert outputs2[0] == ["run1:message1", "run2:message2"]

        # Run 3: Same - all three accumulate.
        result3 = await workflow.run(StateTrackingMessage(data="message3", run_id="run3"))
        assert result3.get_final_state() == WorkflowRunState.IDLE
        outputs3 = result3.get_outputs()
        assert outputs3[0] == ["run1:message1", "run2:message2", "run3:message3"]


async def test_workflow_multiple_runs_no_state_collision_after_rebuild():
    """Rebuilding the Workflow gives a fresh shared-state slate."""
    with tempfile.TemporaryDirectory() as temp_dir:
        storage = FileCheckpointStorage(temp_dir)

        def _build():
            executor = StateTrackingExecutor(id="state_executor")
            return (
                WorkflowBuilder(start_executor=executor, checkpoint_storage=storage)
                .add_edge(executor, executor)
                .build()
            )

        wf1 = _build()
        result1 = await wf1.run(StateTrackingMessage(data="message1", run_id="run1"))
        assert result1.get_outputs()[0] == ["run1:message1"]

        wf2 = _build()
        result2 = await wf2.run(StateTrackingMessage(data="message2", run_id="run2"))
        assert result2.get_outputs()[0] == ["run2:message2"]


@dataclass
class FlakyMessage:
    """A message that can fail on demand for testing state discard behavior."""

    fail: bool


class FlakyStateExecutor(Executor):
    """An executor that fails on demand to test state discard on failure."""

    def __init__(self, id: str, write_staged_event: asyncio.Event | None = None) -> None:
        super().__init__(id=id)
        self._write_staged_event = write_staged_event

    @handler
    async def handle_message(
        self,
        message: FlakyMessage,
        ctx: WorkflowContext[FlakyMessage, str],
    ) -> None:
        if message.fail:
            ctx.set_state("secret", "leaked-from-failed-run")
            # Signal that the write has been staged for deterministic test synchronization
            if self._write_staged_event:
                self._write_staged_event.set()
            # Small delay to ensure cancellation can happen after write is staged
            await asyncio.sleep(0.01)
            raise RuntimeError("simulated transient failure")

        await ctx.yield_output("ok")


async def test_workflow_discards_pending_state_after_failed_superstep():
    """Test that pending state from a failed superstep is discarded and not committed.

    This is a regression test for GitHub issue #7859: pending state writes from
    a failed superstep must not leak into a later successful run on the same
    Workflow instance.
    """
    workflow = WorkflowBuilder(start_executor=FlakyStateExecutor(id="flaky")).build()

    # First run: fails after staging a state write
    with pytest.raises(RuntimeError, match="simulated transient failure"):
        await workflow.run(FlakyMessage(fail=True))

    # Verify the failed run did not leave the staged write pending
    assert workflow._runner.state._pending == {}

    # Second run: succeeds without touching "secret"
    result = await workflow.run(FlakyMessage(fail=False))
    assert result.get_final_state() == WorkflowRunState.IDLE
    assert result.get_outputs() == ["ok"]

    # Verify the leaked state from the failed run is NOT in committed state
    committed_state = workflow._runner.state.export_state()
    assert "secret" not in committed_state


@dataclass
class FanOutTestMessage:
    """Message for fan-out state leak test."""

    should_fail: bool


class FanOutSourceExecutor(Executor):
    """Source executor that sends fan-out test messages."""

    @handler
    async def handle(self, message: FanOutTestMessage, ctx: WorkflowContext[FanOutTestMessage]) -> None:
        # Forward the message to targets
        await ctx.send_message(message)


class FailingTargetExecutor(Executor):
    """Target that fails immediately on execute."""

    def __init__(self, id: str, b_started: asyncio.Event | None = None) -> None:
        super().__init__(id=id)
        self._b_started = b_started

    @handler
    async def handle(self, message: FanOutTestMessage, ctx: WorkflowContext) -> None:
        if message.should_fail:
            # Wait for slow target to start before failing to ensure deterministic ordering
            if self._b_started:
                await self._b_started.wait()
            raise RuntimeError("target A failed")


class SlowStateWritingTargetExecutor(Executor):
    """Target that writes state after being unblocked (vulnerable pattern if not cancelled)."""

    def __init__(self, id: str, b_started: asyncio.Event, release_b: asyncio.Event, b_task_ref: list) -> None:
        super().__init__(id=id)
        self._b_started = b_started
        self._release_b = release_b
        self._b_task_ref = b_task_ref

    @handler
    async def handle(self, message: FanOutTestMessage, ctx: WorkflowContext) -> None:
        self._b_task_ref.append(asyncio.current_task())
        self._b_started.set()
        if message.should_fail:
            await self._release_b.wait()
            ctx.set_state("leak_key", "leaked_value")


async def test_workflow_discards_pending_state_after_fanout_failure():
    """Test that pending state from a fan-out sibling target is discarded when another target fails.

    Regression test for GitHub issue #7859: when a fan-out superstep has one target fail
    while a sibling target is still running, the sibling's state writes must not leak
    into committed state.
    """
    b_started = asyncio.Event()
    release_b = asyncio.Event()
    b_task_ref: list[asyncio.Task] = []

    source = FanOutSourceExecutor(id="source")
    failing_target = FailingTargetExecutor(id="failing_target", b_started=b_started)
    slow_target = SlowStateWritingTargetExecutor(
        id="slow_target", b_started=b_started, release_b=release_b, b_task_ref=b_task_ref
    )

    workflow = WorkflowBuilder(start_executor=source).add_fan_out_edges(source, [failing_target, slow_target]).build()

    # Verify topology: single FanOutEdgeGroup with two targets under one edge_runner
    from agent_framework._workflows._edge import FanOutEdgeGroup

    fan_out_groups = [eg for eg in workflow.edge_groups if isinstance(eg, FanOutEdgeGroup)]
    assert len(fan_out_groups) == 1, f"Expected 1 FanOutEdgeGroup, got {len(fan_out_groups)}"
    assert fan_out_groups[0].target_ids == [failing_target.id, slow_target.id], (
        f"Expected targets [{failing_target.id}, {slow_target.id}], got {fan_out_groups[0].target_ids}"
    )

    async def _run_workflow() -> WorkflowRunResult:
        return await workflow.run(FanOutTestMessage(should_fail=True))

    run_task: asyncio.Task[WorkflowRunResult] = asyncio.create_task(_run_workflow())
    with pytest.raises(RuntimeError, match="target A failed"):
        await asyncio.wait_for(run_task, timeout=5.0)

    release_b.set()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await asyncio.wait_for(b_task_ref[0], timeout=0.5)

    b_task_ref.clear()

    result = await workflow.run(FanOutTestMessage(should_fail=False))
    assert result.get_final_state() == WorkflowRunState.IDLE

    committed_state = workflow._runner.state.export_state()
    assert "leak_key" not in committed_state


async def test_workflow_discards_pending_state_on_cancellation():
    """Test that pending state from a cancelled superstep is discarded and not committed.

    Regression test for PR #8819 review comment: asyncio.CancelledError inherits from
    BaseException (not Exception since Python 3.8), so `except Exception:` never catches it.
    When a superstep's task is cancelled, the discard() call must still run to prevent
    pending writes from leaking into the next run.

    This test creates a workflow that will stage a state write, then yields control
    before completing (via a slow executor). We cancel the task while it's mid-superstep
    to ensure the write is staged and the runner's except block is hit.
    """
    # Use deterministic synchronization to ensure write is staged before cancellation
    write_staged_event = asyncio.Event()
    workflow = WorkflowBuilder(
        start_executor=FlakyStateExecutor(id="flaky", write_staged_event=write_staged_event)
    ).build()

    # Create a task that will stage a state write then fail
    async def _run_failing():
        return await workflow.run(FlakyMessage(fail=True))

    run_task = asyncio.create_task(_run_failing())

    # Wait for the write to be staged before cancelling (deterministic synchronization)
    await write_staged_event.wait()

    # Cancel the task while it's mid-superstep (after write is staged but before error handling completes)
    run_task.cancel()

    # Await the task, confirming CancelledError is raised (discard() must not swallow it)
    with pytest.raises(asyncio.CancelledError):
        await run_task

    # Verify the cancelled run did not leave the staged write pending
    assert workflow._runner.state._pending == {}

    # Second run: succeeds without touching "secret"
    result = await workflow.run(FlakyMessage(fail=False))
    assert result.get_final_state() == WorkflowRunState.IDLE
    assert result.get_outputs() == ["ok"]

    # Verify the leaked state from the cancelled run is NOT in committed state
    committed_state = workflow._runner.state.export_state()
    assert "secret" not in committed_state


async def test_workflow_checkpoint_runtime_only_configuration(
    simple_executor: Executor,
):
    """Test that checkpointing can be configured ONLY at runtime, not at build time."""
    with tempfile.TemporaryDirectory() as temp_dir:
        storage = FileCheckpointStorage(temp_dir)

        # Build workflow WITHOUT checkpointing at build time
        workflow = WorkflowBuilder(start_executor=simple_executor).add_edge(simple_executor, simple_executor).build()

        # Run with runtime checkpoint storage - should create checkpoints
        test_message = WorkflowMessage(data="runtime checkpoint test", source_id="test", target_id=None)
        result = await workflow.run(test_message, checkpoint_storage=storage)
        assert result is not None
        assert result.get_final_state() == WorkflowRunState.IDLE

        # Verify checkpoints were created
        checkpoints = await storage.list_checkpoints(workflow_name=workflow.name)
        assert len(checkpoints) > 0

        # Find a superstep checkpoint to resume from
        checkpoints.sort(key=lambda cp: cp.timestamp)
        resume_checkpoint = next(
            (cp for cp in checkpoints if (cp.metadata or {}).get("checkpoint_type") == "superstep"),
            checkpoints[-1],
        )

        # Create new workflow instance (still without build-time checkpointing)
        workflow_resume = (
            WorkflowBuilder(start_executor=simple_executor).add_edge(simple_executor, simple_executor).build()
        )

        # Resume from checkpoint using runtime checkpoint storage
        result_resumed = await workflow_resume.run(
            checkpoint_id=resume_checkpoint.checkpoint_id, checkpoint_storage=storage
        )
        assert result_resumed is not None
        assert result_resumed.get_final_state() in (
            WorkflowRunState.IDLE,
            WorkflowRunState.IDLE_WITH_PENDING_REQUESTS,
        )


async def test_workflow_checkpoint_runtime_overrides_buildtime(
    simple_executor: Executor,
):
    """Test that runtime checkpoint storage overrides build-time configuration."""
    with (
        tempfile.TemporaryDirectory() as temp_dir1,
        tempfile.TemporaryDirectory() as temp_dir2,
    ):
        buildtime_storage = FileCheckpointStorage(temp_dir1)
        runtime_storage = FileCheckpointStorage(temp_dir2)

        # Build workflow with build-time checkpointing
        workflow = (
            WorkflowBuilder(start_executor=simple_executor, checkpoint_storage=buildtime_storage)
            .add_edge(simple_executor, simple_executor)
            .build()
        )

        # Run with runtime checkpoint storage override
        test_message = WorkflowMessage(data="override test", source_id="test", target_id=None)
        result = await workflow.run(test_message, checkpoint_storage=runtime_storage)
        assert result is not None

        # Verify checkpoints were created in runtime storage, not build-time storage
        buildtime_checkpoints = await buildtime_storage.list_checkpoints(workflow_name=workflow.name)
        runtime_checkpoints = await runtime_storage.list_checkpoints(workflow_name=workflow.name)

        assert len(runtime_checkpoints) > 0, "Runtime storage should have checkpoints"
        assert len(buildtime_checkpoints) == 0, "Build-time storage should have no checkpoints when overridden"


async def test_comprehensive_edge_groups_workflow():
    """Test a workflow that uses SwitchCaseEdgeGroup, FanOutEdgeGroup, and FanInEdgeGroup."""
    from agent_framework import Case, Default

    # Create 6 executors for different roles with different increment values
    router = IncrementExecutor(id="router", limit=1000, increment=1)  # Increment by 1
    processor_a = IncrementExecutor(id="proc_a", limit=1000, increment=1)  # Increment by 1
    processor_b = IncrementExecutor(id="proc_b", limit=1000, increment=2)  # Increment by 2 (different from proc_a)
    fanout_hub = IncrementExecutor(id="fanout_hub", limit=1000, increment=1)  # Increment by 1
    parallel_1 = IncrementExecutor(id="parallel_1", limit=1000, increment=3)  # Increment by 3
    parallel_2 = IncrementExecutor(
        id="parallel_2", limit=1000, increment=5
    )  # Increment by 5 (different from parallel_1)
    aggregator = AggregatorExecutor(id="aggregator")  # Combines results from parallel processors

    # Build workflow with different edge group types:
    # 1. SwitchCase: router -> (proc_a if data < 5, else proc_b)
    # 2. Direct edge: proc_a -> fanout_hub, proc_b -> fanout_hub
    # 3. FanOut: fanout_hub -> [parallel_1, parallel_2]
    # 4. FanIn: [parallel_1, parallel_2] -> aggregator
    workflow = (
        WorkflowBuilder(start_executor=router)
        # Switch-case routing based on message data
        .add_switch_case_edge_group(
            router,
            [
                Case(condition=lambda msg: msg.data < 5, target=processor_a),
                Default(target=processor_b),
            ],
        )
        # Both processors send to fanout hub
        .add_edge(processor_a, fanout_hub)
        .add_edge(processor_b, fanout_hub)
        # Fan out to parallel processors
        .add_fan_out_edges(fanout_hub, [parallel_1, parallel_2])
        # Fan in to aggregator
        .add_fan_in_edges([parallel_1, parallel_2], aggregator)
        .build()
    )

    # Test with small number (should go through processor_a)
    # router(2->3) -> switch routes to proc_a -> proc_a(3->4) -> fanout_hub(4->5)
    # -> [parallel_1(5->8), parallel_2(5->10)] -> aggregator(8+10=18)
    events_small = await workflow.run(NumberMessage(data=2))
    assert events_small.get_final_state() == WorkflowRunState.IDLE
    outputs_small = events_small.get_outputs()
    assert outputs_small[0] == 18  # Exact expected result: 8+10 from parallel processors

    # Test with large number (should go through processor_b)
    # router(8->9) -> switch routes to proc_b -> proc_b(9->11) -> fanout_hub(11->12)
    # -> [parallel_1(12->15), parallel_2(12->17)] -> aggregator(15+17=32)
    events_large = await workflow.run(NumberMessage(data=8))
    assert events_large.get_final_state() == WorkflowRunState.IDLE
    outputs_large = events_large.get_outputs()
    assert outputs_large[0] == 32  # Exact expected result: 15+17 from parallel processors

    # The key verification is that we successfully executed a workflow using all three edge group types
    # and that both switch-case paths work (small vs large numbers)

    # Verify we had multiple events indicating complex execution path
    assert len(events_small) >= 6  # Should have multiple executors involved
    assert len(events_large) >= 6

    # Verify different paths were taken by checking exact results
    assert outputs_small[0] == 18, f"Small number path should result in 18, got {outputs_small[0]}"
    assert outputs_large[0] == 32, f"Large number path should result in 32, got {outputs_large[0]}"
    assert outputs_small[0] != outputs_large[0], "Different paths should produce different results"

    # Both tests should complete successfully, proving all edge group types work

    # Additional verification: check that the workflow contains the expected edge group types
    edge_groups = workflow.edge_groups
    has_switch_case = any(edge_group.__class__.__name__ == "SwitchCaseEdgeGroup" for edge_group in edge_groups)
    has_fan_out = any(edge_group.__class__.__name__ == "FanOutEdgeGroup" for edge_group in edge_groups)
    has_fan_in = any(edge_group.__class__.__name__ == "FanInEdgeGroup" for edge_group in edge_groups)

    assert has_switch_case, "Workflow should contain SwitchCaseEdgeGroup"
    assert has_fan_out, "Workflow should contain FanOutEdgeGroup"
    assert has_fan_in, "Workflow should contain FanInEdgeGroup"


async def test_workflow_switch_case_with_async_condition() -> None:
    """Test that a workflow with switch-case edge group correctly awaits async case conditions."""

    class LeafExecutor(Executor):
        @handler
        async def handle(self, message: NumberMessage, ctx: WorkflowContext[Any, str]) -> None:
            await ctx.yield_output(f"{self.id}:{message.data}")

    router = IncrementExecutor(id="router", limit=1000, increment=1)
    large_handler = LeafExecutor(id="large")
    small_handler = LeafExecutor(id="small")

    async def async_is_large(msg: NumberMessage) -> bool:
        await asyncio.sleep(0)
        return msg.data > 5

    workflow = (
        WorkflowBuilder(start_executor=router)
        .add_switch_case_edge_group(
            router,
            [
                Case(condition=async_is_large, target=large_handler),
                Default(target=small_handler),
            ],
        )
        .build()
    )

    # 1. Input 10 -> router sends 11 -> async_is_large(11) is True -> routes to large_handler
    events_large = await workflow.run(NumberMessage(data=10))
    assert events_large.get_final_state() == WorkflowRunState.IDLE
    assert events_large.get_outputs() == ["large:11"]

    # 2. Input 2 -> router sends 3 -> async_is_large(3) is False -> routes to default (small_handler)
    events_small = await workflow.run(NumberMessage(data=2))
    assert events_small.get_final_state() == WorkflowRunState.IDLE
    assert events_small.get_outputs() == ["small:3"]


async def test_switch_case_cases_can_share_a_target():
    """Test that two switch-case branches can route to the same executor."""
    from agent_framework import Case, Default

    class TaggingExecutor(Executor):
        @handler
        async def tag(self, message: NumberMessage, ctx: WorkflowContext[Any, str]) -> None:
            await ctx.yield_output(f"{self.id}:{message.data}")

    router = IncrementExecutor(id="router", limit=1000, increment=0)
    shared = TaggingExecutor(id="shared")
    fallback = TaggingExecutor(id="fallback")

    workflow = (
        WorkflowBuilder(start_executor=router)
        .add_switch_case_edge_group(
            router,
            [
                Case(condition=lambda msg: msg.data == 1, target=shared),
                Case(condition=lambda msg: msg.data == 2, target=shared),
                Default(target=fallback),
            ],
        )
        .build()
    )

    assert (await workflow.run(NumberMessage(data=1))).get_outputs() == ["shared:1"]
    assert (await workflow.run(NumberMessage(data=2))).get_outputs() == ["shared:2"]
    assert (await workflow.run(NumberMessage(data=3))).get_outputs() == ["fallback:3"]


async def test_workflow_with_simple_cycle_and_exit_condition():
    """Test a simpler workflow with a cycle that has a clear exit condition."""

    # Create a simple cycle: A -> B -> A, with A having an exit condition
    executor_a = IncrementExecutor(id="exec_a", limit=6, increment=2)  # Exit when data >= 6
    executor_b = IncrementExecutor(id="exec_b", limit=1000, increment=1)  # Never exit, just increment

    # Simple cycle: A -> B -> A, A exits when limit reached
    workflow = (
        WorkflowBuilder(start_executor=executor_a)
        .add_edge(executor_a, executor_b)  # A -> B
        .add_edge(executor_b, executor_a)  # B -> A (creates cycle)
        .build()
    )

    # Test the cycle
    # Expected: exec_a(2->4) -> exec_b(4->5) -> exec_a(5->7, completes because 7 >= 6)
    events = await workflow.run(NumberMessage(data=2))
    assert events.get_final_state() == WorkflowRunState.IDLE
    outputs = events.get_outputs()
    assert outputs[0] is not None and outputs[0] >= 6  # Should complete when executor_a reaches its limit

    # Verify cycling occurred (should have events from both executors)
    # Check for executor events that have executor_id
    from agent_framework import WorkflowEvent

    executor_events = [
        e for e in events if isinstance(e, WorkflowEvent) and e.type in ("executor_invoked", "executor_completed")
    ]
    executor_ids = {e.executor_id for e in executor_events}
    assert "exec_a" in executor_ids, "Should have events from executor A"
    assert "exec_b" in executor_ids, "Should have events from executor B"

    # Should have multiple events due to cycling
    assert len(events) >= 4, f"Expected at least 4 events due to cycling, got {len(events)}"


async def test_workflow_concurrent_execution_prevention():
    """Test that concurrent workflow executions are prevented."""
    started = asyncio.Event()
    release = asyncio.Event()

    class GatedExecutor(Executor):
        @handler
        async def handle(self, message: NumberMessage, ctx: WorkflowContext[NumberMessage, int]) -> None:
            started.set()
            await release.wait()
            await ctx.yield_output(message.data)

    executor = GatedExecutor(id="gated_executor")
    workflow = WorkflowBuilder(start_executor=executor).build()

    # Create a task that will run the workflow
    async def run_workflow():
        return await workflow.run(NumberMessage(data=0))

    # Start the first workflow execution
    task1 = asyncio.create_task(run_workflow())

    try:
        await started.wait()
        # The first run stays active regardless of how quickly the runner schedules work.
        with pytest.raises(
            WorkflowException,
            match="Workflow is already running; concurrent runs are not allowed on the same instance.",
        ):
            await workflow.run(NumberMessage(data=0))
    finally:
        release.set()
        result = await task1
    assert result.get_final_state() == WorkflowRunState.IDLE

    # After the first execution completes, we should be able to run again
    result2 = await workflow.run(NumberMessage(data=0))
    assert result2.get_final_state() == WorkflowRunState.IDLE


async def test_workflow_concurrent_execution_prevention_streaming():
    """Test that concurrent workflow streaming executions are prevented."""
    # Create a simple workflow
    executor = IncrementExecutor(id="slow_executor", limit=3, increment=1)
    workflow = WorkflowBuilder(start_executor=executor).build()

    # Create an async generator that will consume the stream slowly
    async def consume_stream_slowly():
        result: list[WorkflowEvent] = []
        async for event in workflow.run(NumberMessage(data=0), stream=True):
            result.append(event)
            await asyncio.sleep(0.01)  # Slow consumption
        return result

    # Start the first streaming execution
    task1 = asyncio.create_task(consume_stream_slowly())

    # Give it a moment to start
    await asyncio.sleep(0.02)

    # Try to start a second concurrent execution - this should fail
    with pytest.raises(
        WorkflowException, match="Workflow is already running; concurrent runs are not allowed on the same instance."
    ):
        await workflow.run(NumberMessage(data=0))

    # Wait for the first task to complete
    result = await task1
    assert len(result) > 0  # Should have received some events

    # After the first execution completes, we should be able to run again
    result2 = await workflow.run(NumberMessage(data=0))
    assert result2.get_final_state() == WorkflowRunState.IDLE


async def test_workflow_concurrent_execution_prevention_mixed_methods():
    """Test that concurrent executions are prevented across different execution methods."""
    # Create a simple workflow
    executor = IncrementExecutor(id="slow_executor", limit=3, increment=1)
    workflow = WorkflowBuilder(start_executor=executor).build()

    # Start a streaming execution
    async def consume_stream():
        result: list[WorkflowEvent] = []
        async for event in workflow.run(NumberMessage(data=0), stream=True):
            result.append(event)
            await asyncio.sleep(0.01)
        return result

    task1 = asyncio.create_task(consume_stream())
    await asyncio.sleep(0.02)  # Let it start

    # Try different execution methods - all should fail
    with pytest.raises(
        WorkflowException, match="Workflow is already running; concurrent runs are not allowed on the same instance."
    ):
        await workflow.run(NumberMessage(data=0))

    with pytest.raises(
        WorkflowException, match="Workflow is already running; concurrent runs are not allowed on the same instance."
    ):
        async for _ in workflow.run(NumberMessage(data=0), stream=True):
            break

    # Wait for the original task to complete
    await task1

    # Now all methods should work again
    result = await workflow.run(NumberMessage(data=0))
    assert result.get_final_state() == WorkflowRunState.IDLE


async def test_workflow_sequential_runs_after_completion() -> None:
    """A completed run must release the runner so the next ``run`` succeeds.

    This is the happy-path counterpart to the concurrent-run guard tests:
    those tests verify that a *concurrent* run is rejected, but they do not
    verify that the lock is actually released afterwards. This test
    exercises that release path explicitly across the three call shapes
    (non-streaming, streaming-iterated, streaming-via-get_final_response)
    and across multiple consecutive turns to catch lock leaks.
    """
    executor = IncrementExecutor(id="seq_executor", limit=3, increment=1)
    workflow = WorkflowBuilder(start_executor=executor).build()

    # Non-streaming -> non-streaming
    r1 = await workflow.run(NumberMessage(data=0))
    assert r1.get_final_state() == WorkflowRunState.IDLE

    r2 = await workflow.run(NumberMessage(data=0))
    assert r2.get_final_state() == WorkflowRunState.IDLE

    # Non-streaming -> streaming-iterated
    stream_events: list[WorkflowEvent] = []
    async for event in workflow.run(NumberMessage(data=0), stream=True):
        stream_events.append(event)
    assert any(e.type == "status" and e.state == WorkflowRunState.IDLE for e in stream_events)

    # Streaming -> streaming via get_final_response (no manual iteration)
    r3 = await workflow.run(NumberMessage(data=0), stream=True).get_final_response()
    assert r3.get_final_state() == WorkflowRunState.IDLE

    # Streaming -> non-streaming (back to the start)
    r4 = await workflow.run(NumberMessage(data=0))
    assert r4.get_final_state() == WorkflowRunState.IDLE


async def test_workflow_unconsumed_stream_releases_run_lock() -> None:
    """An unconsumed stream must not leak the run lock.

    ``Workflow.run`` reserves the runner *synchronously* so that concurrent
    callers are rejected immediately. The reservation is normally released
    by ``_run_core``'s ``finally`` once the stream is iterated. If the
    caller never iterates the stream, a GC-time finalizer must release the
    reservation instead - otherwise every subsequent ``Workflow.run`` call
    on this instance would fail with the concurrent-run error.
    """
    executor = IncrementExecutor(id="unconsumed_stream_exec", limit=3, increment=1)
    workflow = WorkflowBuilder(start_executor=executor).build()

    # Build a stream and immediately drop it without iterating.
    stream = workflow.run(NumberMessage(data=0), stream=True)
    assert stream is not None  # silence unused-variable warnings; stream is GC'd below
    del stream
    gc.collect()
    # Yield to the event loop so any scheduled finalizer work can run.
    await asyncio.sleep(0)

    # The runner should be back to IDLE; a fresh run must succeed.
    result = await workflow.run(NumberMessage(data=0))
    assert result.get_final_state() == WorkflowRunState.IDLE


@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
async def test_workflow_abandoned_stream_finalizes_without_context_errors(
    caplog: pytest.LogCaptureFixture, span_exporter: Any
) -> None:
    """Abandoning a partially consumed graph stream must clean up without context errors."""
    executor = IncrementExecutor(id="abandoned_stream_exec", limit=3, increment=1)
    workflow = WorkflowBuilder(start_executor=executor).build()
    loop = asyncio.get_running_loop()
    loop_errors: list[BaseException] = []
    original_handler = loop.get_exception_handler()

    def capture_loop_exception(_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        exc = context.get("exception")
        if isinstance(exc, BaseException):
            loop_errors.append(exc)
        if original_handler is not None:
            original_handler(_loop, context)

    loop.set_exception_handler(capture_loop_exception)
    try:
        with caplog.at_level(logging.ERROR, logger="opentelemetry"):
            stream = workflow.run(NumberMessage(data=0), stream=True)
            async for event in stream:
                assert event.type == "started"
                break

            del stream
            gc.collect()
            for _ in range(5):
                await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(original_handler)

    assert loop_errors == [], f"Abandoned stream leaked loop exceptions: {loop_errors!r}"
    otel_errors = [
        rec.getMessage()
        for rec in caplog.records
        if "Failed to detach context" in rec.getMessage() or "was created in a different Context" in rec.getMessage()
    ]
    assert otel_errors == [], f"Abandoned stream leaked OpenTelemetry errors: {otel_errors!r}"
    assert any(span.name == "invoke_workflow" for span in span_exporter.get_finished_spans())


async def test_workflow_unawaited_run_coroutine_releases_run_lock() -> None:
    """An un-awaited non-streaming ``run()`` coroutine must also not leak the lock.

    ``Workflow.run`` (non-streaming) returns a coroutine produced by
    ``ResponseStream.get_final_response``. The underlying ResponseStream is
    held alive by that coroutine, so dropping the coroutine without
    awaiting it must still release the reservation via the same GC-time
    fallback used for unconsumed streams.
    """
    executor = IncrementExecutor(id="unawaited_run_exec", limit=3, increment=1)
    workflow = WorkflowBuilder(start_executor=executor).build()

    coro = workflow.run(NumberMessage(data=0))
    # Closing suppresses the "coroutine was never awaited" warning. We cast to
    # ``Any`` because the typed return is ``Awaitable[...]``; in practice it is
    # a coroutine that exposes ``close``.
    cast(Any, coro).close()
    del coro
    gc.collect()
    await asyncio.sleep(0)

    result = await workflow.run(NumberMessage(data=0))
    assert result.get_final_state() == WorkflowRunState.IDLE


async def test_workflow_partial_stream_does_not_clobber_successor_active_run() -> None:
    """A stale ``_run_core`` finalizer must not clear a successor's run lock.

    Repro for the GC-finalizer race the user reported:

    1. Start stream A and consume one event so its body is suspended at a
       ``yield``. Its ``finally`` is now armed and will run when the
       generator is closed.
    2. Drop stream A and ``gc.collect``. The ``_active_run`` weakref's
       referent is gone, so a subsequent ``run()`` will pass the
       concurrency guard - but stream A's async-gen finalizer hasn't
       actually executed yet (``aclose`` is scheduled on the loop).
    3. Synchronously start stream B; ``run()`` installs a fresh weakref
       in ``_active_run``.
    4. Yield to the loop so stream A's stale ``finally`` runs. Without
       the identity check it unconditionally writes
       ``self._active_run = None``, silently disabling the concurrency
       guard for stream B.
    """
    executor = IncrementExecutor(id="stale_finalizer_exec", limit=100, increment=1)
    workflow = WorkflowBuilder(start_executor=executor).build()

    # Step 1: drive stream A's body until it's suspended at its first yield.
    stream_a = workflow.run(NumberMessage(data=0), stream=True)
    aiter_a = stream_a.__aiter__()
    await aiter_a.__anext__()

    # Step 2: drop stream A; GC invalidates the weakref and schedules
    # async-gen close, but does not run the close inline.
    del stream_a
    del aiter_a
    gc.collect()

    # Step 3: synchronously start stream B *before* yielding to the loop,
    # so the stale ``aclose`` for stream A hasn't fired yet.
    stream_b = workflow.run(NumberMessage(data=0), stream=True)
    ref_b = workflow._active_run  # type: ignore[attr-defined]
    assert ref_b is not None and ref_b() is stream_b

    # Step 4: yield enough times for stream A's scheduled aclose to drive
    # its body through ``GeneratorExit`` and into its ``finally``.
    for _ in range(5):
        await asyncio.sleep(0)

    # With the fix, stream B's reservation is still in place. Without it,
    # ``_active_run`` was clobbered to ``None`` and a concurrent run would
    # be (incorrectly) accepted.
    assert workflow._active_run is ref_b  # type: ignore[attr-defined]
    with pytest.raises(
        WorkflowException,
        match="Workflow is already running; concurrent runs are not allowed on the same instance.",
    ):
        await workflow.run(NumberMessage(data=0))

    # Tear down stream B without iterating it (its body never started, so
    # closing it is a no-op for workflow state).
    del stream_b
    del ref_b
    gc.collect()
    await asyncio.sleep(0)


async def test_workflow_partial_stream_does_not_discard_successor_state_writes() -> None:
    """A stale runner finalizer must not discard a successor run's pending state writes.

    Same GC-finalizer race as
    ``test_workflow_partial_stream_does_not_clobber_successor_active_run`` but inside a
    superstep: stream A is dropped while its executor has staged a write, stream B stages
    its own write, then A's deferred ``finally`` runs. It must only discard A's superstep,
    so B's write is committed when B completes.
    """
    a_staged = asyncio.Event()
    b_staged = asyncio.Event()
    release_b = asyncio.Event()

    class _Writer(Executor):
        @handler
        async def handle(self, message: str, ctx: WorkflowContext[str, str]) -> None:
            if message == "A":
                ctx.set_state("a_key", "from-run-A")
                a_staged.set()
                await asyncio.Event().wait()
            else:
                ctx.set_state("b_key", "from-run-B")
                b_staged.set()
                await release_b.wait()
                await ctx.yield_output("b-done")

    workflow = WorkflowBuilder(start_executor=_Writer(id="writer")).build()

    # Drive stream A until its executor has staged a write and is blocked, then drop it.
    stream_a = workflow.run("A", stream=True)
    aiter_a = stream_a.__aiter__()
    while (await aiter_a.__anext__()).type != "executor_invoked":
        pass
    await a_staged.wait()
    del stream_a
    del aiter_a
    gc.collect()

    async def consume_b() -> WorkflowRunResult:
        return await workflow.run("B", stream=True).get_final_response()

    task_b = asyncio.create_task(consume_b())
    await asyncio.wait_for(b_staged.wait(), 5)

    # Let stream A's scheduled aclose run its finally while B's write is pending.
    for _ in range(20):
        await asyncio.sleep(0.01)
    release_b.set()
    result_b = await asyncio.wait_for(task_b, 5)

    assert result_b.get_outputs() == ["b-done"]
    assert result_b.get_final_state() == WorkflowRunState.IDLE
    assert workflow._runner.state.get("b_key") == "from-run-B"  # pyright: ignore[reportPrivateUsage]
    assert workflow._runner.state.get("a_key") is None  # pyright: ignore[reportPrivateUsage]


async def test_workflow_partial_stream_does_not_discard_successor_entry_checkpoint_snapshots() -> None:
    """A stale runner finalizer must not discard snapshots staged by a successor's entry checkpoint.

    Stream A is dropped mid-superstep. Stream B's entry checkpoint stages the writer's snapshot,
    then suspends in the next executor's ``on_checkpoint_save`` while A's deferred ``finally``
    runs. B's entry checkpoint must still hold B's writer snapshot.
    """
    a_staged = asyncio.Event()
    hook_suspended = asyncio.Event()
    release_hook = asyncio.Event()
    gate_armed = False

    class _Writer(Executor):
        def __init__(self, id: str) -> None:
            super().__init__(id=id)
            self.saves = 0

        @handler
        async def handle(self, message: str, ctx: WorkflowContext[str, str]) -> None:
            if message == "A":
                a_staged.set()
                await asyncio.Event().wait()
            else:
                await ctx.yield_output("b-done")

        async def on_checkpoint_save(self) -> dict[str, Any]:
            self.saves += 1
            return {"saves": self.saves}

    class _SuspendingSave(Executor):
        @handler
        async def handle(self, message: str, ctx: WorkflowContext) -> None:
            pass

        async def on_checkpoint_save(self) -> dict[str, Any]:
            if gate_armed:
                hook_suspended.set()
                await release_hook.wait()
            return {}

    storage = InMemoryCheckpointStorage()
    writer = _Writer(id="writer")
    workflow = (
        WorkflowBuilder(start_executor=writer, checkpoint_storage=storage)
        .add_edge(writer, _SuspendingSave(id="gate"))
        .build()
    )

    stream_a = workflow.run("A", stream=True)
    aiter_a = stream_a.__aiter__()
    while (await aiter_a.__anext__()).type != "executor_invoked":
        pass
    await a_staged.wait()
    a_checkpoint_ids = set(await storage.list_checkpoint_ids(workflow_name=workflow.name))
    del stream_a
    del aiter_a
    gc.collect()

    gate_armed = True
    task_b = asyncio.create_task(workflow.run("B", stream=True).get_final_response())
    await asyncio.wait_for(hook_suspended.wait(), 5)

    # Let stream A's scheduled aclose run its finally while B's writer snapshot is pending.
    for _ in range(20):
        await asyncio.sleep(0.01)
    release_hook.set()
    result_b = await asyncio.wait_for(task_b, 5)
    assert result_b.get_outputs() == ["b-done"]

    checkpoints = await storage.list_checkpoints(workflow_name=workflow.name)
    [b_entry] = [c for c in checkpoints if c.checkpoint_id not in a_checkpoint_ids and c.iteration_count == 0]
    assert b_entry.state[EXECUTOR_STATE_KEY]["writer"] == {"saves": 2}


async def test_workflow_partial_stream_cancellation_write_not_committed_by_successor() -> None:
    """A dropped run's cancellation cleanup must not write into a successor run's state.

    Stream A is dropped while its executor is blocked. Stream B passes its run start and stages its
    own write, then A is finalized: its executor's ``finally`` writes state during cancellation.
    B's superstep commit must keep B's write and must not persist A's cleanup write.
    """
    a_blocked = asyncio.Event()
    b_staged = asyncio.Event()
    release_b = asyncio.Event()

    class _Router(Executor):
        @handler
        async def handle(self, message: str, ctx: WorkflowContext[str]) -> None:
            await ctx.send_message(message, target_id=f"worker_{message.lower()}")

    class _WorkerA(Executor):
        @handler
        async def handle(self, message: str, ctx: WorkflowContext) -> None:
            try:
                a_blocked.set()
                await asyncio.Event().wait()
            finally:
                ctx.set_state("a_cleanup", "from-run-A")

    class _WorkerB(Executor):
        @handler
        async def handle(self, message: str, ctx: WorkflowContext[str, str]) -> None:
            ctx.set_state("b_key", "from-run-B")
            b_staged.set()
            await release_b.wait()
            await ctx.yield_output("b-done")

    # Separate workers so B's superstep is not serialized behind A's blocked handler.
    router = _Router(id="router")
    workflow = (
        WorkflowBuilder(start_executor=router)
        .add_edge(router, _WorkerA(id="worker_a"))
        .add_edge(router, _WorkerB(id="worker_b"))
        .build()
    )

    stream_a = workflow.run("A", stream=True)
    aiter_a = stream_a.__aiter__()
    while (event := await aiter_a.__anext__()).type != "executor_invoked" or event.executor_id != "worker_a":
        pass
    await a_blocked.wait()
    # Keep A's generator so its finalization can be ordered after B's run start.
    generator_a = cast(Any, stream_a)._iterator
    del stream_a
    del aiter_a
    gc.collect()

    task_b = asyncio.create_task(workflow.run("B", stream=True).get_final_response())
    await asyncio.wait_for(b_staged.wait(), 5)

    # Finalize A the way the event loop does for a dropped stream.
    await generator_a.aclose()
    release_b.set()
    result_b = await asyncio.wait_for(task_b, 5)

    assert result_b.get_outputs() == ["b-done"]
    committed = workflow._runner.state.export_state()  # pyright: ignore[reportPrivateUsage]
    assert committed["b_key"] == "from-run-B"
    assert "a_cleanup" not in committed


@pytest.mark.parametrize("operation", ["discard", "commit", "import_state", "begin_epoch"])
async def test_workflow_partial_stream_cancellation_state_operation_ignored_for_successor(operation: str) -> None:
    """A dropped run's cancellation cleanup must not discard, commit, import into or take over a successor's state.

    Stream A is dropped while its executor is blocked. Stream B stages its own write, then A is
    finalized and its executor's ``finally`` calls the operation on ``ctx.state``. B's writes, staged
    before and after that call, must stay pending until B's superstep boundary and then be committed,
    and A's import must not land.
    """
    a_blocked = asyncio.Event()
    b_staged = asyncio.Event()
    release_b = asyncio.Event()

    class _Router(Executor):
        @handler
        async def handle(self, message: str, ctx: WorkflowContext[str]) -> None:
            await ctx.send_message(message, target_id=f"worker_{message.lower()}")

    class _WorkerA(Executor):
        @handler
        async def handle(self, message: str, ctx: WorkflowContext) -> None:
            try:
                a_blocked.set()
                await asyncio.Event().wait()
            finally:
                if operation == "import_state":
                    ctx.state.import_state({"a_import": "from-run-A"})
                else:
                    getattr(ctx.state, operation)()

    class _WorkerB(Executor):
        @handler
        async def handle(self, message: str, ctx: WorkflowContext[str, str]) -> None:
            ctx.set_state("b_key", "from-run-B")
            b_staged.set()
            await release_b.wait()
            ctx.set_state("b_late", "from-run-B")
            await ctx.yield_output("b-done")

    router = _Router(id="router")
    workflow = (
        WorkflowBuilder(start_executor=router)
        .add_edge(router, _WorkerA(id="worker_a"))
        .add_edge(router, _WorkerB(id="worker_b"))
        .build()
    )

    stream_a = workflow.run("A", stream=True)
    aiter_a = stream_a.__aiter__()
    while (event := await aiter_a.__anext__()).type != "executor_invoked" or event.executor_id != "worker_a":
        pass
    await a_blocked.wait()
    generator_a = cast(Any, stream_a)._iterator
    del stream_a
    del aiter_a
    gc.collect()

    task_b = asyncio.create_task(workflow.run("B", stream=True).get_final_response())
    await asyncio.wait_for(b_staged.wait(), 5)

    await generator_a.aclose()
    state = workflow._runner.state  # pyright: ignore[reportPrivateUsage]
    before_boundary = state.export_state()
    assert "b_key" not in before_boundary
    assert "a_import" not in before_boundary
    assert state.get("b_key") == "from-run-B"

    release_b.set()
    result_b = await asyncio.wait_for(task_b, 5)

    assert result_b.get_outputs() == ["b-done"]
    committed = state.export_state()
    assert committed["b_key"] == "from-run-B"
    assert committed["b_late"] == "from-run-B"
    assert "a_import" not in committed


async def test_workflow_partial_stream_sync_handler_late_write_does_not_overwrite_successor() -> None:
    """A dropped run's sync handler must not overwrite a successor's pending write after its deep copy.

    Cancelling the ``asyncio.to_thread`` await does not stop the worker thread. Stream A's sync
    handler passes the ownership check and is held inside the deep copy of its value while A is
    dropped and stream B stages the same key. When A's copy finishes, B's pending value must stay.
    """
    copy_started = threading.Event()
    release_copy = threading.Event()
    a_returned = threading.Event()
    b_staged = asyncio.Event()
    release_b = asyncio.Event()

    class _HeldCopy:
        def __deepcopy__(self, memo: dict[int, Any]) -> str:
            copy_started.set()
            release_copy.wait(5)
            return "from-run-A"

    class _Router(Executor):
        @handler
        async def handle(self, message: str, ctx: WorkflowContext[str]) -> None:
            await ctx.send_message(message, target_id=f"worker_{message.lower()}")

    def worker_a(message: str, ctx: WorkflowContext) -> None:
        try:
            ctx.set_state("key", _HeldCopy())
        finally:
            a_returned.set()

    class _WorkerB(Executor):
        @handler
        async def handle(self, message: str, ctx: WorkflowContext[str, str]) -> None:
            ctx.set_state("key", "from-run-B")
            b_staged.set()
            await release_b.wait()
            await ctx.yield_output("b-done")

    router = _Router(id="router")
    workflow = (
        WorkflowBuilder(start_executor=router)
        .add_edge(router, FunctionExecutor(worker_a, id="worker_a"))
        .add_edge(router, _WorkerB(id="worker_b"))
        .build()
    )

    stream_a = workflow.run("A", stream=True)
    aiter_a = stream_a.__aiter__()
    while (event := await aiter_a.__anext__()).type != "executor_invoked" or event.executor_id != "worker_a":
        pass
    assert await asyncio.to_thread(copy_started.wait, 5)
    generator_a = cast(Any, stream_a)._iterator
    del stream_a
    del aiter_a
    gc.collect()
    # Finalize A while its worker thread is still inside the deep copy.
    await generator_a.aclose()

    task_b = asyncio.create_task(workflow.run("B", stream=True).get_final_response())
    await asyncio.wait_for(b_staged.wait(), 5)

    release_copy.set()
    assert await asyncio.to_thread(a_returned.wait, 5)
    state = workflow._runner.state  # pyright: ignore[reportPrivateUsage]
    assert state.get("key") == "from-run-B"

    release_b.set()
    result_b = await asyncio.wait_for(task_b, 5)

    assert result_b.get_outputs() == ["b-done"]
    assert state.export_state()["key"] == "from-run-B"


async def test_workflow_sequential_run_started_from_executor_task_commits_state() -> None:
    """A run started by a task that an executor created must commit its own state writes.

    The task inherits the first run's superstep context. It waits for the first run to finish and then
    starts a valid sequential run on the same workflow; that run's setup and superstep commits belong to it.
    """
    first_done = asyncio.Event()
    second_runs: list[asyncio.Task[WorkflowRunResult]] = []

    async def run_second() -> WorkflowRunResult:
        await first_done.wait()
        return await workflow.run("second", function_invocation_kwargs={"marker": "second"})

    class _Writer(Executor):
        @handler
        async def handle(self, message: str, ctx: WorkflowContext[str, str]) -> None:
            if message == "first":
                second_runs.append(asyncio.create_task(run_second()))
            else:
                ctx.set_state("second_key", "from-second-run")
            await ctx.yield_output(f"{message}-done")

    workflow = WorkflowBuilder(start_executor=_Writer(id="writer")).build()

    first = await workflow.run("first")
    assert first.get_outputs() == ["first-done"]
    first_done.set()
    second = await asyncio.wait_for(second_runs[0], 5)

    assert second.get_outputs() == ["second-done"]
    committed = workflow._runner.state.export_state()  # pyright: ignore[reportPrivateUsage]
    assert committed["second_key"] == "from-second-run"
    assert committed[WORKFLOW_RUN_KWARGS_KEY]["function_invocation_kwargs"] == {"__global__": {"marker": "second"}}


async def test_workflow_executor_task_stays_stale_after_running_the_workflow_again() -> None:
    """A task created by an executor stays bound to that executor's epoch after it runs the workflow again.

    The task waits for run A, runs the workflow again (run C), and then, while a later run D is active,
    writes state through A's old context. Run D must not commit that write.
    """
    a_done = asyncio.Event()
    c_done = asyncio.Event()
    d_running = asyncio.Event()
    leaked = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []

    async def rerun_then_write(old_ctx: WorkflowContext[str, str]) -> None:
        await a_done.wait()
        await workflow.run("C")
        c_done.set()
        await d_running.wait()
        old_ctx.set_state("leak", "from-task")
        leaked.set()

    class _Writer(Executor):
        @handler
        async def handle(self, message: str, ctx: WorkflowContext[str, str]) -> None:
            if message == "A":
                tasks.append(asyncio.create_task(rerun_then_write(ctx)))
            elif message == "D":
                d_running.set()
                await leaked.wait()
            await ctx.yield_output(f"{message}-done")

    workflow = WorkflowBuilder(start_executor=_Writer(id="writer")).build()

    await workflow.run("A")
    a_done.set()
    await asyncio.wait_for(c_done.wait(), 5)
    result_d = await asyncio.wait_for(workflow.run("D"), 5)
    await asyncio.wait_for(tasks[0], 5)

    assert result_d.get_outputs() == ["D-done"]
    assert "leak" not in workflow._runner.state.export_state()  # pyright: ignore[reportPrivateUsage]


async def test_workflow_build_checkpoint_does_not_commit_dropped_run_thread_write() -> None:
    """A dropped run's sync handler write that lands after the run's finalizer must not reach a checkpoint.

    Stream A's sync handler is held inside the deep copy of its value while A is dropped and finalized, then
    released, so its write lands between runs. Building a checkpoint of the idle workflow must neither commit
    that write nor include it.
    """
    copy_started = threading.Event()
    release_copy = threading.Event()
    a_returned = threading.Event()

    class _HeldCopy:
        def __deepcopy__(self, memo: dict[int, Any]) -> str:
            copy_started.set()
            release_copy.wait(5)
            return "from-run-A"

    def writer(message: str, ctx: WorkflowContext) -> None:
        try:
            ctx.set_state("key", _HeldCopy())
        finally:
            a_returned.set()

    workflow = WorkflowBuilder(start_executor=FunctionExecutor(writer, id="writer")).build()

    stream_a = workflow.run("A", stream=True)
    aiter_a = stream_a.__aiter__()
    while (await aiter_a.__anext__()).type != "executor_invoked":
        pass
    assert await asyncio.to_thread(copy_started.wait, 5)
    generator_a = cast(Any, stream_a)._iterator
    del stream_a
    del aiter_a
    gc.collect()
    await generator_a.aclose()

    release_copy.set()
    assert await asyncio.to_thread(a_returned.wait, 5)

    runner = workflow._runner  # pyright: ignore[reportPrivateUsage]
    checkpoint = await runner.build_checkpoint()

    assert "key" not in runner.state.export_state()
    assert "key" not in checkpoint.state


async def test_workflow_stale_runtime_checkpoint_storage_not_inherited() -> None:
    """A new run must not inherit a prior run's leftover runtime checkpoint storage.

    If a run that set a runtime ``checkpoint_storage`` override is dropped before
    its async-generator finalizer clears it, the override can linger on the
    ``RunnerContext`` while ``_is_run_active()`` already reports False. ``run()``
    defensively clears that stale override so a subsequent run that does not pass
    its own ``checkpoint_storage`` does not silently checkpoint into it.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        leftover_storage = FileCheckpointStorage(temp_dir)
        executor = IncrementExecutor(id="stale_storage_exec", limit=3, increment=1)
        workflow = WorkflowBuilder(start_executor=executor).build()

        assert isinstance(workflow._runner.context, InProcRunnerContext)  # pyright: ignore[reportPrivateUsage]

        # Simulate a leftover runtime override from a dropped prior run.
        workflow._runner.context.set_runtime_checkpoint_storage(leftover_storage)  # pyright: ignore[reportPrivateUsage]

        # A fresh run without its own checkpoint_storage must not use the leftover.
        result = await workflow.run(NumberMessage(data=0))
        assert result.get_final_state() == WorkflowRunState.IDLE

        checkpoints = await leftover_storage.list_checkpoints(workflow_name=workflow.name)
        assert checkpoints == [], "Stale runtime checkpoint storage must not be inherited by a new run"
        assert workflow._runner.context._runtime_checkpoint_storage is None  # pyright: ignore[reportPrivateUsage]


async def test_workflow_partial_stream_does_not_clobber_successor_runtime_storage() -> None:
    """A stale ``_run_core`` finalizer must not clear a successor's runtime storage.

    Same GC-finalizer race as
    ``test_workflow_partial_stream_does_not_clobber_successor_active_run`` but for the
    runtime checkpoint storage override: the dropped run's deferred ``finally`` must
    only clear the override if it still owns it, otherwise it wipes the successor
    run's storage.
    """
    with (
        tempfile.TemporaryDirectory() as temp_dir_a,
        tempfile.TemporaryDirectory() as temp_dir_b,
    ):
        storage_a = FileCheckpointStorage(temp_dir_a)
        storage_b = FileCheckpointStorage(temp_dir_b)
        executor = IncrementExecutor(id="storage_finalizer_exec", limit=100, increment=1)
        workflow = WorkflowBuilder(start_executor=executor).build()
        context = workflow._runner.context  # pyright: ignore[reportPrivateUsage]

        assert isinstance(context, InProcRunnerContext)

        # Step 1: drive stream A's body to its first yield so it set storage_a.
        stream_a = workflow.run(NumberMessage(data=0), checkpoint_storage=storage_a, stream=True)
        aiter_a = stream_a.__aiter__()
        await aiter_a.__anext__()
        assert context._runtime_checkpoint_storage is storage_a  # pyright: ignore[reportPrivateUsage]

        # Step 2: drop stream A; the weakref dies and async-gen close is scheduled
        # but not run inline.
        del stream_a
        del aiter_a
        gc.collect()

        # Step 3: synchronously start stream B with its own storage and drive it to
        # its first yield so it set storage_b and took ownership of the override.
        stream_b = workflow.run(NumberMessage(data=0), checkpoint_storage=storage_b, stream=True)
        aiter_b = stream_b.__aiter__()
        await aiter_b.__anext__()
        assert context._runtime_checkpoint_storage is storage_b  # pyright: ignore[reportPrivateUsage]

        # Step 4: yield enough for stream A's scheduled aclose to drive its body
        # through ``GeneratorExit`` and into its ``finally``.
        for _ in range(5):
            await asyncio.sleep(0)

        # With the ownership guard, stream B's override survives. Without it, A's
        # stale finalizer would have cleared it.
        assert context._runtime_checkpoint_storage is storage_b  # pyright: ignore[reportPrivateUsage]

        # Tear down stream B.
        del stream_b
        del aiter_b
        gc.collect()
        await asyncio.sleep(0)


async def test_workflow_serializes_concurrent_delivery_to_same_executor():
    """Messages delivered to one executor within a superstep must be processed serially.

    A start executor fans out to two intermediate executors that both send to a single
    target in the same superstep. The runner dispatches those two deliveries concurrently
    (they have different source executors), but the target must process them one at a time
    rather than interleaving at ``await`` points.
    """

    class _FanSource(Executor):
        def __init__(self, id: str, label: str) -> None:
            super().__init__(id=id)
            self._label = label

        @handler
        async def run(self, message: str, ctx: WorkflowContext[str]) -> None:
            await ctx.send_message(self._label)

    class _SerialTarget(Executor):
        def __init__(self, id: str) -> None:
            super().__init__(id=id)
            self.active = 0
            self.max_active = 0
            self.received: list[str] = []

        @handler
        async def run(self, message: str, ctx: WorkflowContext[str]) -> None:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            # Yield control. If execution were not serialized per executor, a concurrent
            # delivery would enter here and push ``active`` (and ``max_active``) to 2.
            await asyncio.sleep(0)
            self.received.append(message)
            self.active -= 1

    start = _FanSource(id="start", label="go")
    source_a = _FanSource(id="a", label="from_a")
    source_b = _FanSource(id="b", label="from_b")
    target = _SerialTarget(id="target")

    # superstep 1: start -> {a, b}; superstep 2: a -> target, b -> target (both in the
    # same superstep); superstep 3: target receives both deliveries and processes them serially.
    workflow = (
        WorkflowBuilder(start_executor=start)
        .add_edge(start, source_a)
        .add_edge(start, source_b)
        .add_edge(source_a, target)
        .add_edge(source_b, target)
        .build()
    )

    await workflow.run("go")

    assert target.max_active == 1, "Target processed concurrent deliveries (executions overlapped)"
    assert sorted(target.received) == ["from_a", "from_b"]


def test_executor_serialization_lock_is_loop_scoped():
    """The per-executor serialization lock must be created under the running loop.

    Executors are often constructed outside an event loop and may be reused across loops
    (e.g. successive ``asyncio.run`` calls). The lock is created lazily and re-created when
    the running loop changes, so reuse never raises ``asyncio.Lock`` "bound to a different
    event loop". Creating it eagerly in ``__init__`` and binding it to the first loop would.
    """

    class _Noop(Executor):
        @handler
        async def run(self, message: str, ctx: WorkflowContext[str]) -> None: ...

    executor = _Noop(id="noop")

    async def _grab_lock() -> asyncio.Lock:
        return executor._get_execution_lock()  # pyright: ignore[reportPrivateUsage]

    # Each ``asyncio.run`` uses a fresh event loop; the lock must be re-created per loop.
    lock_loop_1 = asyncio.run(_grab_lock())
    lock_loop_2 = asyncio.run(_grab_lock())

    assert lock_loop_1 is not lock_loop_2


def test_workflow_instance_can_be_reused_across_event_loops():
    """A workflow built once can be re-run across separate event loops.

    Both the per-executor ``asyncio.Lock`` and the runner context's ``asyncio.Queue`` bind to
    the first event loop they are awaited under. They are re-created lazily under the running
    loop, so successive ``asyncio.run`` calls on the same workflow instance do not raise
    "bound to a different event loop".
    """

    class _Echo(Executor):
        @handler
        async def run(self, message: str, ctx: WorkflowContext[Any, str]) -> None:
            await ctx.yield_output(message)

    workflow = WorkflowBuilder(start_executor=_Echo(id="echo")).build()

    async def _run(message: str) -> WorkflowRunResult:
        return await workflow.run(message)

    # A fresh event loop per run; reuse must not raise "bound to a different event loop".
    result_1 = asyncio.run(_run("a"))
    result_2 = asyncio.run(_run("b"))

    assert result_1.get_final_state() == WorkflowRunState.IDLE
    assert result_2.get_final_state() == WorkflowRunState.IDLE
    assert result_1.get_outputs() == ["a"]
    assert result_2.get_outputs() == ["b"]


class _StreamingTestAgent(BaseAgent):
    """Test agent that supports both streaming and non-streaming modes."""

    def __init__(self, *, reply_text: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._reply_text = reply_text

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
        messages: str | Content | Message | Sequence[str | Content | Message] | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse] | ResponseStream[AgentResponseUpdate, AgentResponse]:
        if stream:

            async def _stream() -> AsyncIterable[AgentResponseUpdate]:
                # Simulate streaming by yielding character by character
                for char in self._reply_text:
                    yield AgentResponseUpdate(contents=[Content.from_text(text=char)])

            return ResponseStream(_stream(), finalizer=AgentResponse.from_updates)

        async def _run() -> AgentResponse:
            return AgentResponse(messages=[Message("assistant", [self._reply_text])])

        return _run()


async def test_agent_streaming_vs_non_streaming() -> None:
    """Test that stream=True/False both emit output events (type='output') with the right data types."""
    agent = _StreamingTestAgent(id="test_agent", name="TestAgent", reply_text="Hello World")
    agent_exec = AgentExecutor(agent, id="agent_exec")

    workflow = WorkflowBuilder(start_executor=agent_exec).build()

    # Test non-streaming mode with run()
    result = await workflow.run("test message")

    # Filter for agent events (result is a list of events)
    agent_run_events = [e for e in result if e.type == "output" and isinstance(e.data, AgentResponse)]
    agent_update_events = [e for e in result if e.type == "output" and isinstance(e.data, AgentResponseUpdate)]

    # In non-streaming mode, should have output event with AgentResponse, no AgentResponseUpdate
    assert len(agent_run_events) == 1, "Expected exactly one output event with AgentResponse in non-streaming mode"
    assert len(agent_update_events) == 0, "Expected no output event with AgentResponseUpdate in non-streaming mode"
    assert agent_run_events[0].executor_id == "agent_exec"
    assert agent_run_events[0].data is not None
    assert agent_run_events[0].data.messages[0].text == "Hello World"

    # Test streaming mode with run(stream=True)
    stream_events: list[WorkflowEvent] = []
    async for event in workflow.run("test message", stream=True):
        stream_events.append(event)

    # Filter for agent events
    agent_response: list[AgentResponse[Any]] = [
        cast(AgentResponse[Any], e.data)  # pyright: ignore[reportUnknownMemberType]
        for e in stream_events
        if e.type == "output" and isinstance(e.data, AgentResponse)
    ]
    agent_response_updates = [
        e.data for e in stream_events if e.type == "output" and isinstance(e.data, AgentResponseUpdate)
    ]

    # In streaming mode, should have AgentResponseUpdate, no AgentResponse
    assert len(agent_response) == 0, "Expected no AgentResponse in streaming mode"
    assert len(agent_response_updates) > 0, "Expected AgentResponseUpdate events in streaming mode"

    # Verify we got incremental updates (one per character in "Hello World")
    assert len(agent_response_updates) == len("Hello World"), "Expected one update per character"

    # Verify the updates build up to the full message
    accumulated_text = "".join([
        e.contents[0].text
        for e in agent_response_updates
        if e.contents
        and isinstance(e.contents[0], Content)
        and e.contents[0].type == "text"
        and e.contents[0].text is not None
    ])
    assert accumulated_text == "Hello World", f"Expected 'Hello World', got '{accumulated_text}'"


async def test_workflow_run_inflight_messages_guard(simple_executor: Executor) -> None:
    """``run(message=...)`` must reject in-flight executor messages from a prior run.

    Workflows preserve state and pending messages across :meth:`Workflow.run`
    calls. If a prior run aborted before the runner drained those pending
    messages (e.g. it raised :class:`WorkflowConvergenceException`), the next
    fresh-message call should fail loudly instead of silently mixing the
    leftover messages with the new turn. The supported recovery path is to
    resume from a checkpoint; there is no in-process recovery hatch.
    """
    workflow = WorkflowBuilder(start_executor=simple_executor).add_edge(simple_executor, simple_executor).build()
    test_message = WorkflowMessage(data="test", source_id="test", target_id=None)

    # Simulate an aborted prior run by leaving a message in the runner context.
    workflow._runner.context._messages["test"] = [test_message]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert await workflow._runner.context.has_messages()

    with pytest.raises(RuntimeError, match="in-flight executor messages"):
        await workflow.run(test_message)

    with pytest.raises(RuntimeError, match="in-flight executor messages"):
        async for _ in workflow.run(test_message, stream=True):
            pass


async def test_workflow_run_parameter_validation(simple_executor: Executor) -> None:
    """Test that stream properly validate parameter combinations."""
    workflow = WorkflowBuilder(start_executor=simple_executor).add_edge(simple_executor, simple_executor).build()

    test_message = WorkflowMessage(data="test", source_id="test", target_id=None)

    # Valid: message only (new run)
    result = await workflow.run(test_message)
    assert result.get_final_state() == WorkflowRunState.IDLE

    # Invalid: message + checkpoint_id (mutually exclusive). Multi-turn
    # state preservation is handled by Workflow.run preserving state across
    # calls, so the host pattern is two separate calls (restore-then-run),
    # not a single combined call.
    with pytest.raises(ValueError, match="Cannot provide both 'message' and 'checkpoint_id'"):
        await workflow.run(test_message, checkpoint_id="some-checkpoint")

    with pytest.raises(ValueError, match="Cannot provide both 'message' and 'checkpoint_id'"):
        async for _ in workflow.run(test_message, checkpoint_id="some-checkpoint", stream=True):
            pass

    # Invalid: none of message or checkpoint_id
    with pytest.raises(ValueError, match="Must provide at least one of"):
        await workflow.run()

    # Invalid: none of message or checkpoint_id (streaming)
    with pytest.raises(ValueError, match="Must provide at least one of"):
        async for _ in workflow.run(stream=True):
            pass


async def test_workflow_run_stream_parameter_validation(
    simple_executor: Executor,
) -> None:
    """Test stream=True specific parameter validation scenarios."""
    workflow = WorkflowBuilder(start_executor=simple_executor).add_edge(simple_executor, simple_executor).build()

    test_message = WorkflowMessage(data="test", source_id="test", target_id=None)

    # Valid: message only (new run)
    events: list[WorkflowEvent] = []
    async for event in workflow.run(test_message, stream=True):
        events.append(event)
    assert any(e.type == "status" and e.state == WorkflowRunState.IDLE for e in events)

    # Invalid combinations already tested in test_workflow_run_parameter_validation
    # This test ensures streaming works correctly for valid parameters


# region Output executor filtering tests


class OutputProducerExecutor(Executor):
    """An executor that produces a unique output value for testing output filtering."""

    def __init__(self, id: str, output_value: int) -> None:
        super().__init__(id=id)
        self.output_value = output_value

    @handler
    async def handle_message(self, message: NumberMessage, ctx: WorkflowContext[NumberMessage, int]) -> None:
        await ctx.yield_output(self.output_value)


class PassthroughExecutor(Executor):
    """An executor that passes through messages and produces an output."""

    def __init__(self, id: str, output_value: int) -> None:
        super().__init__(id=id)
        self.output_value = output_value

    @handler
    async def handle_message(self, message: NumberMessage, ctx: WorkflowContext[NumberMessage, int]) -> None:
        await ctx.yield_output(self.output_value)
        await ctx.send_message(message)


async def test_output_executors_empty_yields_all_outputs() -> None:
    """Test that omitted output selection yields all outputs for compatibility."""
    # Create executors that each produce different outputs
    executor_a = PassthroughExecutor(id="executor_a", output_value=10)
    executor_b = OutputProducerExecutor(id="executor_b", output_value=20)

    # Build workflow with a -> b
    workflow = WorkflowBuilder(start_executor=executor_a).add_edge(executor_a, executor_b).build()

    result = await workflow.run(NumberMessage(data=0))
    outputs = result.get_outputs()

    # Both executors' outputs should be present
    assert len(outputs) == 2
    assert outputs == [10, 20]

    output_events = [event for event in result if event.type == "output"]
    assert len(output_events) == 2
    assert output_events[0].executor_id == "executor_a"
    assert output_events[1].executor_id == "executor_b"


async def test_output_executors_filters_outputs_non_streaming() -> None:
    """Test that only outputs from specified executors are yielded in non-streaming mode."""
    # Create executors that each produce different outputs
    executor_a = PassthroughExecutor(id="executor_a", output_value=10)
    executor_b = OutputProducerExecutor(id="executor_b", output_value=20)

    # Build workflow with a -> b
    workflow = (
        WorkflowBuilder(start_executor=executor_a, output_from=[executor_b]).add_edge(executor_a, executor_b).build()
    )

    result = await workflow.run(NumberMessage(data=0))
    outputs = result.get_outputs()

    # Only executor_b's output should be present
    assert len(outputs) == 1
    assert outputs[0] == 20

    output_events = [event for event in result if event.type == "output"]
    assert len(output_events) == 1
    assert output_events[0].executor_id == "executor_b"


async def test_output_executors_filters_outputs_streaming() -> None:
    """Test that only outputs from specified executors are yielded in streaming mode."""
    # Create executors that each produce different outputs
    executor_a = PassthroughExecutor(id="executor_a", output_value=100)
    executor_b = OutputProducerExecutor(id="executor_b", output_value=200)

    # Build workflow with a -> b
    workflow = (
        WorkflowBuilder(start_executor=executor_a, output_from=[executor_a]).add_edge(executor_a, executor_b).build()
    )

    # Collect outputs from streaming
    output_events: list[WorkflowEvent] = []
    async for event in workflow.run(NumberMessage(data=0), stream=True):
        if event.type == "output":
            output_events.append(event)

    # Only executor_a's output should be present
    assert len(output_events) == 1
    assert output_events[0].data == 100
    assert output_events[0].executor_id == "executor_a"


async def test_output_executors_with_multiple_specified_executors() -> None:
    """Test filtering with multiple executors in the output list."""
    # Create three executors with pass-through to reach all of them
    executor_a = PassthroughExecutor(id="executor_a", output_value=1)
    executor_b = PassthroughExecutor(id="executor_b", output_value=2)
    executor_c = OutputProducerExecutor(id="executor_c", output_value=3)

    # Build workflow with a -> b -> c
    workflow = (
        WorkflowBuilder(start_executor=executor_a, output_from=[executor_a, executor_c])
        .add_edge(executor_a, executor_b)
        .add_edge(executor_b, executor_c)
        .build()
    )

    result = await workflow.run(NumberMessage(data=0))
    outputs = result.get_outputs()

    # Only executor_a and executor_c outputs should be present
    assert len(outputs) == 2
    assert 1 in outputs  # executor_a
    assert 3 in outputs  # executor_c
    assert 2 not in outputs  # executor_b should be filtered out


async def test_output_executors_with_nonexistent_executor_id() -> None:
    """Test that specifying a non-existent executor ID doesn't break the workflow."""
    from agent_framework._workflows._workflow import OutputDesignation

    executor_a = OutputProducerExecutor(id="executor_a", output_value=42)

    workflow = WorkflowBuilder(start_executor=executor_a).build()

    # Designate a nonexistent executor so the workflow-level filter drops every yield.
    workflow._output_designation = OutputDesignation(outputs=frozenset({"nonexistent_executor"}))  # type: ignore[attr-defined]
    workflow._runner.context.set_yield_output_classifier(workflow._output_designation.classify)  # type: ignore[attr-defined, reportPrivateUsage]

    result = await workflow.run(NumberMessage(data=0))
    outputs = result.get_outputs()

    # No outputs should be yielded since the executor ID doesn't match
    assert len(outputs) == 0


async def test_output_executors_filtering_with_fan_in() -> None:
    """Test output filtering in a fan-in workflow."""

    class FanOutStartExecutor(Executor):
        """Executor that sends messages to fan-out targets."""

        @handler
        async def handle(self, message: NumberMessage, ctx: WorkflowContext[NumberMessage, int]) -> None:
            await ctx.yield_output(999)  # This should be filtered out
            await ctx.send_message(NumberMessage(data=5))

    class FanOutTargetExecutor(Executor):
        """Executor that processes fan-out messages."""

        def __init__(self, id: str, increment: int) -> None:
            super().__init__(id=id)
            self.increment = increment

        @handler
        async def handle(self, message: NumberMessage, ctx: WorkflowContext[NumberMessage, int]) -> None:
            await ctx.yield_output(888)  # This should be filtered out
            await ctx.send_message(NumberMessage(data=message.data + self.increment))

    # Create executors for fan-in pattern
    executor_start = FanOutStartExecutor(id="executor_start")
    executor_a = FanOutTargetExecutor(id="executor_a", increment=10)
    executor_b = FanOutTargetExecutor(id="executor_b", increment=20)
    aggregator = AggregatorExecutor(id="aggregator")

    # Build fan-in workflow: start -> [a, b] -> aggregator
    workflow = (
        WorkflowBuilder(start_executor=executor_start, output_from=[aggregator])
        .add_fan_out_edges(executor_start, [executor_a, executor_b])
        .add_fan_in_edges([executor_a, executor_b], aggregator)
        .build()
    )

    result = await workflow.run(NumberMessage(data=0))
    outputs = result.get_outputs()

    # Only aggregator output should be present
    # executor_a sends 5+10=15, executor_b sends 5+20=25, aggregator sums: 15+25=40
    assert len(outputs) == 1
    assert outputs[0] == 40


async def test_output_executors_filtering_with_run_responses() -> None:
    """Test output filtering works correctly with run(responses=...) method."""
    executor = MockExecutorRequestApproval(id="approval_executor")

    workflow = WorkflowBuilder(start_executor=executor, output_from=[executor]).build()

    # Run workflow which will request approval
    result = await workflow.run(NumberMessage(data=42))

    # Get request info events
    request_events = result.get_request_info_events()
    assert len(request_events) == 1

    # Send approval response
    responses = {request_events[0].request_id: ApprovalMessage(approved=True)}
    response_result = await workflow.run(responses=responses)
    outputs = response_result.get_outputs()

    # Output should be yielded since approval_executor is in output_executors
    assert len(outputs) == 1
    assert outputs[0] == 42


async def test_output_executors_filtering_with_run_responses_streaming() -> None:
    """Test output filtering works correctly with run(responses=..., stream=True) method."""
    executor = MockExecutorRequestApproval(id="approval_executor")

    workflow = WorkflowBuilder(start_executor=executor).build()

    # Run workflow which will request approval
    events_list: list[WorkflowEvent] = []
    async for event in workflow.run(NumberMessage(data=99), stream=True):
        events_list.append(event)

    # Get request info events
    request_events = [e for e in events_list if e.type == "request_info"]
    assert len(request_events) == 1

    # Designate a different executor so the workflow-level filter drops the approval yield.
    from agent_framework._workflows._workflow import OutputDesignation

    workflow._output_designation = OutputDesignation(outputs=frozenset({"other_executor"}))  # type: ignore[attr-defined]
    workflow._runner.context.set_yield_output_classifier(workflow._output_designation.classify)  # type: ignore[attr-defined, reportPrivateUsage]

    # Send approval response via streaming
    responses = {request_events[0].request_id: ApprovalMessage(approved=True)}
    output_events: list[WorkflowEvent] = []
    async for event in workflow.run(responses=responses, stream=True):
        if event.type == "output":
            output_events.append(event)

    # No outputs should be yielded since approval_executor is not in output_executors
    assert len(output_events) == 0


# endregion


# ---------------------------------------------------------------------------
# Pause checkpoint resolution (AG-UI interrupt metadata)
# ---------------------------------------------------------------------------


class _ApprovalExecutor(Executor):
    def __init__(self) -> None:
        super().__init__(id="approval_executor")

    @handler
    async def start(self, message: Any, ctx: WorkflowContext) -> None:
        del message
        function_call = Content.from_function_call(
            call_id="refund-call",
            name="submit_refund",
            arguments={"order_id": "12345"},
        )
        approval_request = Content.from_function_approval_request(id="approval-1", function_call=function_call)
        await ctx.request_info(approval_request, Content, request_id="approval-1")

    @response_handler
    async def handle_approval(self, original_request: Content, response: Content, ctx: WorkflowContext) -> None:
        del original_request, response
        await ctx.yield_output("done")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]


@pytest.mark.asyncio
async def test_resolve_pause_checkpoint_id_prefers_runner_over_shared_latest() -> None:
    storage = InMemoryCheckpointStorage()
    workflow = WorkflowBuilder(start_executor=_ApprovalExecutor(), checkpoint_storage=storage).build()
    async for _ in workflow.run("go", stream=True):
        pass

    pause_id = workflow.get_last_checkpoint_id()
    assert pause_id is not None

    competing = WorkflowCheckpoint(
        workflow_name=workflow.name,
        graph_signature_hash="competing",
        pending_request_info_events={},
        timestamp="9999-01-01T00:00:00+00:00",
    )
    await storage.save(competing)

    # Workflow owns the run baseline captured at run() start.
    resolved = await workflow.resolve_pause_checkpoint_id(
        {"approval-1"},
        checkpoint_storage=storage,
    )
    assert resolved == pause_id


@pytest.mark.asyncio
async def test_resolve_pause_checkpoint_id_requires_run_scoped_change_without_storage() -> None:
    workflow = WorkflowBuilder(start_executor=_ApprovalExecutor()).build()
    workflow._runner._previous_checkpoint_id = "leftover"  # pyright: ignore[reportPrivateUsage]
    workflow._run_baseline_checkpoint_id = "leftover"  # pyright: ignore[reportPrivateUsage]

    assert await workflow.resolve_pause_checkpoint_id({"approval-1"}) is None
    assert (
        await workflow.resolve_pause_checkpoint_id(
            {"approval-1"},
            baseline_checkpoint_id=None,
        )
        == "leftover"
    )


@pytest.mark.asyncio
async def test_resolve_pause_checkpoint_id_excludes_restored_checkpoint() -> None:
    """After resume, the restored id must not be re-advertised if a new pause save fails."""
    storage = InMemoryCheckpointStorage()
    workflow = WorkflowBuilder(start_executor=_ApprovalExecutor(), checkpoint_storage=storage).build()

    async for _ in workflow.run("go", stream=True):
        pass
    restored = workflow.get_last_checkpoint_id()
    assert restored is not None

    # Simulate a resume that restored `restored` but did not persist a newer pause.
    workflow._run_baseline_checkpoint_id = restored  # pyright: ignore[reportPrivateUsage]
    workflow._restored_checkpoint_id = restored  # pyright: ignore[reportPrivateUsage]
    workflow._runner._previous_checkpoint_id = restored  # pyright: ignore[reportPrivateUsage]

    assert (
        await workflow.resolve_pause_checkpoint_id(
            {"approval-1"},
            checkpoint_storage=storage,
            known_checkpoint_id=restored,
        )
        is None
    )


@pytest.mark.asyncio
async def test_resolve_pause_checkpoint_id_uses_builder_storage() -> None:
    storage = InMemoryCheckpointStorage()
    workflow = WorkflowBuilder(start_executor=_ApprovalExecutor(), checkpoint_storage=storage).build()
    async for _ in workflow.run("go", stream=True):
        pass

    pause_id = workflow.get_last_checkpoint_id()
    resolved = await workflow.resolve_pause_checkpoint_id({"approval-1"})
    assert resolved == pause_id
