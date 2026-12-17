# Copyright (c) Microsoft. All rights reserved.

"""Tests for the functional workflow API (@workflow, @step, RunContext)."""

from __future__ import annotations

import asyncio
import contextvars
import gc
import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from types import FunctionType
from typing import Any, cast, overload

import pytest

from agent_framework import (
    AgentResponseUpdate,
    CheckpointID,
    CheckpointStorage,
    Content,
    ExperimentalFeature,
    FunctionalWorkflow,
    FunctionalWorkflowAgent,
    FunctionalWorkflowDefinition,
    InMemoryCheckpointStorage,
    RunContext,
    StepWrapper,
    SupportsAgentRun,
    WorkflowCheckpoint,
    WorkflowEvent,
    WorkflowEventSource,
    WorkflowRunResult,
    WorkflowRunState,
    get_run_context,
    step,
    workflow,
)
from agent_framework._workflows._functional import RunContext as _RunContext
from agent_framework._workflows._functional import _get_step_wrapper_identity

_factory_step_calls: list[str] = []

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@overload
def built_workflow(func: Callable[..., Awaitable[Any]]) -> FunctionalWorkflow: ...


@overload
def built_workflow(
    *,
    name: str | None = None,
    description: str | None = None,
    checkpoint_storage: CheckpointStorage | None = None,
) -> Callable[[Callable[..., Awaitable[Any]]], FunctionalWorkflow]: ...


def built_workflow(
    func: Callable[..., Awaitable[Any]] | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    checkpoint_storage: CheckpointStorage | None = None,
) -> FunctionalWorkflow | Callable[[Callable[..., Awaitable[Any]]], FunctionalWorkflow]:
    """Build a fresh executable workflow for behavior-focused tests."""

    def decorate(fn: Callable[..., Awaitable[Any]]) -> FunctionalWorkflow:
        return workflow(name=name, description=description)(fn).build(checkpoint_storage=checkpoint_storage)

    return decorate(func) if func is not None else decorate


@step
async def add_one(x: int) -> int:
    return x + 1


@step
async def double(x: int) -> int:
    return x * 2


@step
async def to_upper(s: str) -> str:
    return s.upper()


@step(name="custom_name")
async def named_step(x: int) -> int:
    return x + 10


@step
async def failing_step(x: int) -> int:
    raise ValueError(f"step failed with {x}")


# ---------------------------------------------------------------------------
# Basic execution
# ---------------------------------------------------------------------------


class TestBasicExecution:
    async def test_simple_sequential_pipeline(self):
        @built_workflow
        async def pipeline(x: int) -> int:
            a = await add_one(x)
            return await double(a)

        result = await pipeline.run(5)
        assert isinstance(result, WorkflowRunResult)
        outputs = result.get_outputs()
        assert outputs == [12]  # (5+1)*2

    async def test_workflow_with_string_data(self):
        @built_workflow
        async def upper_pipeline(text: str) -> str:
            return await to_upper(text)

        result = await upper_pipeline.run("hello")
        assert result.get_outputs() == ["HELLO"]

    async def test_workflow_returns_result(self):
        @built_workflow
        async def simple(x: int) -> int:
            return await add_one(x)

        result = await simple.run(10)
        assert result.get_outputs() == [11]

    async def test_workflow_name_defaults_to_function_name(self):
        @built_workflow
        async def my_pipeline(x: int) -> int:
            return x

        assert my_pipeline.name == "my_pipeline"

    async def test_workflow_custom_name(self):
        @built_workflow(name="custom_wf", description="A test workflow")
        async def wf(x: int) -> int:
            return x

        assert wf.name == "custom_wf"
        assert wf.description == "A test workflow"


# ---------------------------------------------------------------------------
# Event emission
# ---------------------------------------------------------------------------


class TestEventEmission:
    async def test_step_events_emitted(self):
        @built_workflow
        async def pipeline(x: int) -> int:
            return await add_one(x)

        result = await pipeline.run(5)
        event_types = [e.type for e in result]
        assert "executor_invoked" in event_types
        assert "executor_completed" in event_types
        assert "output" in event_types

    async def test_step_events_carry_executor_id(self):
        @built_workflow
        async def pipeline(x: int) -> int:
            return await add_one(x)

        result = await pipeline.run(5)
        invoked_events = [e for e in result if e.type == "executor_invoked"]
        assert len(invoked_events) == 1
        assert invoked_events[0].executor_id == "add_one"

        completed_events = [e for e in result if e.type == "executor_completed"]
        assert len(completed_events) == 1
        assert completed_events[0].executor_id == "add_one"
        assert completed_events[0].data == 6

    async def test_status_events_in_timeline(self):
        @built_workflow
        async def pipeline(x: int) -> int:
            return x

        result = await pipeline.run(1)
        states = [e.state for e in result.status_timeline()]
        assert WorkflowRunState.IN_PROGRESS in states
        assert WorkflowRunState.IDLE in states

    async def test_final_state_is_idle(self):
        @built_workflow
        async def pipeline(x: int) -> int:
            return x

        result = await pipeline.run(1)
        assert result.get_final_state() == WorkflowRunState.IDLE

    async def test_custom_event(self):
        from agent_framework import WorkflowEvent

        @built_workflow
        async def pipeline(x: int, ctx: RunContext) -> int:
            await ctx.add_event(WorkflowEvent("intermediate", executor_id="pipeline", data="custom_data"))
            return x

        result = await pipeline.run(1)
        intermediate_events = [e for e in result if e.type == "intermediate"]
        assert len(intermediate_events) == 1
        assert intermediate_events[0].data == "custom_data"


# ---------------------------------------------------------------------------
# Parallel execution
# ---------------------------------------------------------------------------


class TestParallelExecution:
    async def test_parallel_tasks_with_gather(self):
        @step
        async def slow_add(x: int) -> int:
            await asyncio.sleep(0.01)
            return x + 1

        @step
        async def slow_double(x: int) -> int:
            await asyncio.sleep(0.01)
            return x * 2

        @built_workflow
        async def parallel_wf(x: int) -> list[int]:
            a, b = await asyncio.gather(slow_add(x), slow_double(x))
            return [a, b]

        result = await parallel_wf.run(5)
        outputs = result.get_outputs()
        assert outputs == [[6, 10]]

    async def test_parallel_events_all_emitted(self):
        @step
        async def task_a(x: int) -> int:
            return x + 1

        @step
        async def task_b(x: int) -> int:
            return x * 2

        @built_workflow
        async def par_wf(x: int) -> tuple[int, int]:
            a, b = await asyncio.gather(task_a(x), task_b(x))
            return (a, b)

        result = await par_wf.run(3)
        invoked = [e for e in result if e.type == "executor_invoked"]
        completed = [e for e in result if e.type == "executor_completed"]
        assert len(invoked) == 2
        assert len(completed) == 2


# ---------------------------------------------------------------------------
# HITL (request_info / resume)
# ---------------------------------------------------------------------------


class TestHITL:
    async def test_workflow_definition_builds_isolated_pending_continuations(self):
        @workflow
        async def review_wf(doc: str, ctx: RunContext) -> str:
            feedback = await ctx.request_info(doc, response_type=str)
            return f"{doc}:{feedback}"

        assert not hasattr(review_wf, "run")

        caller_a = review_wf.build()
        caller_b = review_wf.build()

        caller_a_paused = await caller_a.run("caller-a")
        request_id = caller_a_paused.get_request_info_events()[0].request_id

        with pytest.raises(ValueError, match="no pending request_info events"):
            await caller_b.run(responses={request_id: "caller-b-response"})

        caller_a_completed = await caller_a.run(responses={request_id: "caller-a-response"})
        assert caller_a_completed.get_outputs() == ["caller-a:caller-a-response"]

    async def test_build_does_not_inherit_checkpoint_storage_by_default(self):
        @workflow
        async def review_wf(doc: str) -> str:
            return doc

        caller = review_wf.build()

        with pytest.raises(ValueError, match="checkpoint_storage"):
            await caller.run(checkpoint_id="missing")

    async def test_build_accepts_tenant_scoped_checkpoint_storage(self):
        caller_storage = InMemoryCheckpointStorage()

        @workflow
        async def review_wf(doc: str, ctx: RunContext) -> str:
            return await ctx.request_info(doc, response_type=str)

        caller = review_wf.build(checkpoint_storage=caller_storage)
        await caller.run("caller")

        assert len(await caller_storage.list_checkpoints(workflow_name="review_wf")) == 1

    async def test_request_info_interrupts(self):
        @built_workflow
        async def review_wf(doc: str, ctx: RunContext) -> str:
            feedback = await ctx.request_info({"draft": doc}, response_type=str, request_id="req1")
            return f"Final: {feedback}"

        # Phase 1: should interrupt with pending request
        result = await review_wf.run("my doc")
        assert result.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        request_events = result.get_request_info_events()
        assert len(request_events) == 1
        assert request_events[0].request_id == "req1"

    async def test_request_info_resume(self):
        @built_workflow
        async def review_wf(doc: str, ctx: RunContext) -> str:
            feedback = await ctx.request_info({"draft": doc}, response_type=str, request_id="req1")
            return f"Final: {feedback}"

        # Phase 1
        result1 = await review_wf.run("my doc")
        assert result1.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS

        # Phase 2: resume with response
        result2 = await review_wf.run(responses={"req1": "Looks great!"})
        outputs = result2.get_outputs()
        assert outputs == ["Final: Looks great!"]
        assert result2.get_final_state() == WorkflowRunState.IDLE

    async def test_request_info_resume_rejects_response_type_mismatch(self):
        @built_workflow
        async def typed_wf(data: str, ctx: RunContext) -> str:
            answer = await ctx.request_info("number", response_type=int, request_id="typed")
            return f"{answer}:{type(answer).__name__}"

        await typed_wf.run("input")

        with pytest.raises(ValueError, match="Response type mismatch for request ID typed"):
            await typed_wf.run(responses={"typed": "not-an-int"})

    async def test_request_info_resume_coerces_json_like_response(self):
        @dataclass
        class Decision:
            approved: bool

        @built_workflow
        async def typed_wf(data: str, ctx: RunContext) -> str:
            decision = await ctx.request_info("decision", response_type=Decision, request_id="decision")
            return f"{decision.approved}:{type(decision).__name__}"

        await typed_wf.run("input")
        result = await typed_wf.run(responses={"decision": {"approved": True}})

        assert result.get_outputs() == ["True:Decision"]

    async def test_request_info_resume_converts_text_to_content(self):
        @built_workflow
        async def content_wf(data: str, ctx: RunContext) -> str:
            answer = await ctx.request_info("message", response_type=Content, request_id="content")
            assert isinstance(answer, Content)
            return f"{answer.type}:{answer.text}"

        await content_wf.run("input")
        result = await content_wf.run(responses={"content": "hello"})

        assert result.get_outputs() == ["text:hello"]

    async def test_fresh_message_while_pending_requests_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        """A fresh message while request_info events are pending is allowed but logs a warning."""

        @built_workflow
        async def review_wf(doc: str, ctx: RunContext) -> str:
            feedback = await ctx.request_info({"draft": doc}, response_type=str, request_id="req1")
            return f"Final: {feedback}"

        result1 = await review_wf.run("my doc")
        assert result1.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS

        # Starting fresh input while a request is pending does not abandon it, but advances
        # workflow state so a later response may apply to a moved-on workflow -> warn (but proceed).
        with caplog.at_level(logging.WARNING):
            await review_wf.run("another doc")

        assert "request_info event(s) are still pending" in caplog.text
        assert "a fresh message" in caplog.text

    async def test_responses_while_pending_requests_does_not_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        """Delivering responses is the normal completion path and must not warn."""

        @built_workflow
        async def review_wf(doc: str, ctx: RunContext) -> str:
            feedback = await ctx.request_info({"draft": doc}, response_type=str, request_id="req1")
            return f"Final: {feedback}"

        result1 = await review_wf.run("my doc")
        assert result1.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS

        caplog.clear()
        with caplog.at_level(logging.WARNING):
            result2 = await review_wf.run(responses={"req1": "Looks great!"})

        assert result2.get_final_state() == WorkflowRunState.IDLE
        assert "still pending" not in caplog.text

    async def test_untyped_ctx_parameter(self):
        """ctx is injected by parameter name even without a RunContext annotation."""

        @built_workflow  # pyright: ignore[reportUnknownArgumentType]
        async def review_wf(doc: str, ctx) -> str:  # pyright: ignore[reportMissingParameterType, reportUnknownParameterType]
            feedback: str = await ctx.request_info({"draft": doc}, response_type=str, request_id="req1")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            return f"Final: {feedback}"

        result1 = await review_wf.run("my doc")
        assert result1.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS

        result2 = await review_wf.run(responses={"req1": "LGTM"})
        assert result2.get_outputs() == ["Final: LGTM"]

    async def test_multiple_sequential_interrupts(self):
        @built_workflow
        async def multi_hitl(data: str, ctx: RunContext) -> str:
            r1 = await ctx.request_info("step1", response_type=str, request_id="r1")
            r2 = await ctx.request_info("step2", response_type=str, request_id="r2")
            return f"{r1}+{r2}"

        # Phase 1: first interrupt
        result1 = await multi_hitl.run("start")
        assert len(result1.get_request_info_events()) == 1
        assert result1.get_request_info_events()[0].request_id == "r1"

        # Phase 2: respond to first, hits second
        result2 = await multi_hitl.run(responses={"r1": "A"})
        assert len(result2.get_request_info_events()) == 1
        assert result2.get_request_info_events()[0].request_id == "r2"

        # Phase 3: respond to second
        result3 = await multi_hitl.run(responses={"r1": "A", "r2": "B"})
        assert result3.get_outputs() == ["A+B"]

    async def test_request_info_auto_generates_id(self):
        @built_workflow
        async def auto_id_wf(x: int, ctx: RunContext) -> None:
            await ctx.request_info("need data", response_type=str)

        result = await auto_id_wf.run(1)
        events = result.get_request_info_events()
        assert len(events) == 1
        assert events[0].request_id  # should be a non-empty uuid string


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    async def test_step_failure_propagates(self):
        @built_workflow
        async def failing_wf(x: int) -> None:
            await failing_step(x)

        with pytest.raises(ValueError, match="step failed with 42"):
            await failing_wf.run(42)

    async def test_step_failure_emits_executor_failed(self):
        @built_workflow
        async def failing_wf(x: int) -> None:
            await failing_step(x)

        # Use stream to collect events before the raise
        stream = failing_wf.run(42, stream=True)
        events: list[WorkflowEvent[object]] = []
        with pytest.raises(ValueError):
            async for event in stream:
                events.append(event)

        failed_events = [e for e in events if e.type == "executor_failed"]
        assert len(failed_events) == 1
        assert failed_events[0].executor_id == "failing_step"

    async def test_workflow_failure_emits_failed_status(self):
        @built_workflow
        async def bad_wf(x: int) -> None:
            raise RuntimeError("workflow broke")

        stream = bad_wf.run(42, stream=True)
        events: list[WorkflowEvent[object]] = []
        with pytest.raises(RuntimeError, match="workflow broke"):
            async for event in stream:
                events.append(event)

        failed_events = [e for e in events if e.type == "failed"]
        assert len(failed_events) == 1
        status_events = [e for e in events if e.type == "status"]
        assert any(e.state == WorkflowRunState.FAILED for e in status_events)

    async def test_invalid_params_message_and_responses(self):
        @built_workflow
        async def wf(x: int) -> None:
            pass

        with pytest.raises(ValueError, match="Cannot provide both"):
            await wf.run("hello", responses={"r1": "val"})

    async def test_invalid_params_message_and_checkpoint(self):
        @built_workflow
        async def wf(x: int) -> None:
            pass

        with pytest.raises(ValueError, match="Cannot provide both"):
            await wf.run("hello", checkpoint_id="abc")

    async def test_invalid_params_nothing(self):
        @built_workflow
        async def wf(x: int) -> None:
            pass

        with pytest.raises(ValueError, match="Must provide at least one"):
            await wf.run()


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------


class TestStreaming:
    async def test_streaming_yields_events(self):
        @built_workflow
        async def pipeline(x: int) -> int:
            return await add_one(x)

        stream = pipeline.run(5, stream=True)
        events: list[WorkflowEvent[object]] = []
        async for event in stream:
            events.append(event)

        event_types = [e.type for e in events]
        assert "started" in event_types
        assert "executor_invoked" in event_types
        assert "executor_completed" in event_types
        assert "output" in event_types

    async def test_streaming_final_response(self):
        @built_workflow
        async def pipeline(x: int) -> int:
            return await add_one(x)

        stream = pipeline.run(5, stream=True)
        final = await stream.get_final_response()
        assert isinstance(final, WorkflowRunResult)
        assert final.get_outputs() == [6]

    async def test_streaming_context_reports_streaming(self):
        streaming_flag = None

        @built_workflow
        async def wf(x: int, ctx: RunContext) -> int:
            nonlocal streaming_flag
            streaming_flag = ctx.is_streaming()  # type: ignore[assignment]
            return x

        stream = wf.run(1, stream=True)
        await stream.get_final_response()
        assert streaming_flag is True

        streaming_flag = None
        await wf.run(1)
        assert streaming_flag is False

    async def test_abandoned_stream_finalizes_without_event_loop_error(self, caplog: pytest.LogCaptureFixture) -> None:
        """Breaking out of a streaming run must not leak ContextVar tokens on GC.

        Regression for https://github.com/microsoft/agent-framework/issues/7787:
        the run span and ``_framework_event_origin()`` used to stay open across
        event yields, so abandoning the stream and letting it be garbage-collected
        reset those tokens from a different Context.
        """
        loop = asyncio.get_running_loop()
        loop_errors: list[BaseException] = []
        original_handler = loop.get_exception_handler()

        def _capture_loop_exception(_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
            exc = context.get("exception")
            if isinstance(exc, BaseException):
                loop_errors.append(exc)
            if original_handler is not None:
                original_handler(_loop, context)

        loop.set_exception_handler(_capture_loop_exception)

        @built_workflow
        async def pipeline(x: int) -> int:
            return await add_one(x)

        try:
            with caplog.at_level(logging.ERROR, logger="opentelemetry"):
                stream = pipeline.run(5, stream=True)
                async for _event in stream:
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
            if "Failed to detach context" in rec.getMessage()
            or "was created in a different Context" in rec.getMessage()
        ]
        assert otel_errors == [], f"Abandoned stream leaked OpenTelemetry errors: {otel_errors!r}"

        follow_up = await pipeline.run(6)
        assert follow_up.get_outputs() == [7]

    async def test_nested_processing_span_parents_under_workflow_run(self, span_exporter: Any) -> None:
        """Spans opened during ``_execute`` must parent under the unattached ``invoke_workflow`` span."""
        from agent_framework.observability import OtelAttr, create_processing_span

        @step
        async def traced_add(x: int) -> int:
            with create_processing_span("traced_add", "StepWrapper", "int", "int"):
                return x + 1

        @built_workflow
        async def pipeline(x: int) -> int:
            return await traced_add(x)

        span_exporter.clear()  # type: ignore[attr-defined]
        result = await pipeline.run(5)
        assert result.get_outputs() == [6]

        spans = span_exporter.get_finished_spans()  # type: ignore[attr-defined]
        run_spans = [s for s in spans if s.name == f"invoke_workflow {pipeline.name}"]
        process_spans = [s for s in spans if s.name == f"{OtelAttr.EXECUTOR_PROCESS_SPAN} traced_add"]
        assert len(run_spans) == 1
        assert len(process_spans) == 1
        process_parent = process_spans[0].parent
        assert process_parent is not None
        assert process_parent.span_id == run_spans[0].context.span_id

    async def test_started_event_origin_is_framework_after_origin_manager_closes(self) -> None:
        """Framework lifecycle events stay tagged FRAMEWORK even when yielded outside the origin CM."""

        @built_workflow
        async def pipeline(x: int) -> int:
            return await add_one(x)

        stream = pipeline.run(5, stream=True)
        started = await anext(aiter(stream))
        assert started.type == "started"
        assert started.origin == WorkflowEventSource.FRAMEWORK
        await stream.get_final_response()


# ---------------------------------------------------------------------------
# Step passthrough outside workflow
# ---------------------------------------------------------------------------


class TestStepPassthrough:
    async def test_step_works_outside_workflow(self):
        result = await add_one(10)
        assert result == 11

    async def test_named_step_outside_workflow(self):
        result = await named_step(5)
        assert result == 15

    def test_step_wrapper_name(self):
        assert add_one.name == "add_one"
        assert named_step.name == "custom_name"

    def test_step_wrapper_is_step_wrapper(self):
        assert isinstance(add_one, StepWrapper)
        assert isinstance(named_step, StepWrapper)


# ---------------------------------------------------------------------------
# State management
# ---------------------------------------------------------------------------


class TestStateManagement:
    async def test_get_set_state(self):
        @built_workflow
        async def stateful_wf(x: int, ctx: RunContext) -> int:
            ctx.set_state("counter", x)
            return ctx.get_state("counter")

        result = await stateful_wf.run(42)
        assert result.get_outputs() == [42]

    async def test_get_state_default(self):
        @built_workflow
        async def wf(x: int, ctx: RunContext) -> str:
            return ctx.get_state("missing", "default_val")

        result = await wf.run(1)
        assert result.get_outputs() == ["default_val"]


# ---------------------------------------------------------------------------
# Checkpointing
# ---------------------------------------------------------------------------


class TestCheckpointing:
    async def test_checkpoint_save_and_restore(self):
        storage = InMemoryCheckpointStorage()

        @step
        async def expensive(x: int) -> int:
            return x * 100

        @built_workflow(checkpoint_storage=storage)
        async def ckpt_wf(x: int) -> int:
            return await expensive(x)

        result = await ckpt_wf.run(5)
        assert result.get_outputs() == [500]

        # Verify checkpoints were saved: 1 per-step + 1 final
        checkpoints = await storage.list_checkpoints(workflow_name="ckpt_wf")
        assert len(checkpoints) == 2

    async def test_checkpoint_runtime_storage_override(self):
        storage = InMemoryCheckpointStorage()

        @step
        async def compute(x: int) -> int:
            return x + 1

        @built_workflow
        async def wf(x: int) -> int:
            return await compute(x)

        result = await wf.run(10, checkpoint_storage=storage)
        assert result.get_outputs() == [11]
        # 1 per-step checkpoint + 1 final checkpoint
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        assert len(checkpoints) == 2

    async def test_checkpoint_restore_replays_cached_tasks(self):
        storage = InMemoryCheckpointStorage()
        call_count = 0

        @step(replay_key=lambda x: str(x))
        async def counting_task(x: int) -> int:
            nonlocal call_count
            call_count += 1
            return x + 1

        @built_workflow(checkpoint_storage=storage)
        async def wf(x: int) -> int:
            return await counting_task(x)

        # First run
        result1 = await wf.run(5)
        assert result1.get_outputs() == [6]
        assert call_count == 1

        # Get checkpoint ID
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        ckpt_id = checkpoints[0].checkpoint_id

        # Restore — step should replay from cache
        result2 = await wf.run(checkpoint_id=ckpt_id)
        assert result2.get_outputs() == [6]
        assert call_count == 1  # not called again

    async def test_checkpoint_hitl_resume(self):
        storage = InMemoryCheckpointStorage()

        @built_workflow(checkpoint_storage=storage)
        async def hitl_wf(doc: str, ctx: RunContext) -> str:
            feedback = await ctx.request_info({"draft": doc}, response_type=str, request_id="req1")
            return f"Done: {feedback}"

        # Phase 1: interrupt
        result1 = await hitl_wf.run("draft text")
        assert result1.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS

        # Get checkpoint
        checkpoints = await storage.list_checkpoints(workflow_name="hitl_wf")
        ckpt_id = checkpoints[0].checkpoint_id

        # Phase 2: restore and respond
        result2 = await hitl_wf.run(checkpoint_id=ckpt_id, responses={"req1": "Approved!"})
        assert result2.get_outputs() == ["Done: Approved!"]

    async def test_checkpoint_without_storage_raises(self):
        @built_workflow
        async def wf(x: int) -> int:
            return x

        with pytest.raises(ValueError, match="checkpoint_storage"):
            await wf.run(checkpoint_id="nonexistent")

    async def test_checkpoint_preserves_state(self):
        storage = InMemoryCheckpointStorage()

        @built_workflow(checkpoint_storage=storage)
        async def stateful_wf(x: int, ctx: RunContext) -> str:
            ctx.set_state("key", "value")
            feedback = await ctx.request_info("need info", response_type=str, request_id="r1")
            val = ctx.get_state("key")
            return f"{val}:{feedback}"

        # Phase 1
        result1 = await stateful_wf.run(1)
        assert result1.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS

        # Phase 2: restore and respond
        checkpoints = await storage.list_checkpoints(workflow_name="stateful_wf")
        ckpt_id = checkpoints[0].checkpoint_id

        result2 = await stateful_wf.run(checkpoint_id=ckpt_id, responses={"r1": "hello"})
        assert result2.get_outputs() == ["value:hello"]

    async def test_per_step_checkpoint_enables_crash_recovery(self):
        """Simulates crash recovery: step 1 completes and is checkpointed,
        then the workflow crashes in step 2. Restoring from the per-step
        checkpoint should replay step 1 from cache without re-executing it."""
        storage = InMemoryCheckpointStorage()
        step1_calls = 0
        step2_calls = 0

        @step(replay_key=lambda x: str(x))
        async def slow_step1(x: int) -> int:
            nonlocal step1_calls
            step1_calls += 1
            return x + 10

        @step(replay_key=lambda x: str(x))
        async def crashing_step2(x: int) -> int:
            nonlocal step2_calls
            step2_calls += 1
            if step2_calls == 1:
                raise RuntimeError("simulated crash")
            return x * 2

        @built_workflow(checkpoint_storage=storage)
        async def crash_wf(x: int) -> int:
            a = await slow_step1(x)
            return await crashing_step2(a)

        # First run: step1 succeeds and checkpoints, step2 crashes
        with pytest.raises(RuntimeError, match="simulated crash"):
            await crash_wf.run(5)

        assert step1_calls == 1
        assert step2_calls == 1

        # A per-step checkpoint was saved after step1 completed
        checkpoints = await storage.list_checkpoints(workflow_name="crash_wf")
        assert len(checkpoints) >= 1
        ckpt_id = checkpoints[0].checkpoint_id

        # Restore from checkpoint: step1 replays from cache, step2 runs fresh
        result = await crash_wf.run(checkpoint_id=ckpt_id)
        assert result.get_outputs() == [30]  # (5+10)*2
        assert step1_calls == 1  # NOT called again — replayed from cache
        assert step2_calls == 2  # called again, succeeds this time

    async def test_per_step_checkpoint_chain(self):
        """Each step creates a new checkpoint chained to the previous one."""
        storage = InMemoryCheckpointStorage()

        @step
        async def s1(x: int) -> int:
            return x + 1

        @step
        async def s2(x: int) -> int:
            return x + 2

        @step
        async def s3(x: int) -> int:
            return x + 3

        @built_workflow(checkpoint_storage=storage)
        async def multi_step_wf(x: int) -> int:
            a = await s1(x)
            b = await s2(a)
            return await s3(b)

        result = await multi_step_wf.run(0)
        assert result.get_outputs() == [6]  # 0+1+2+3

        # 3 per-step checkpoints + 1 final = 4
        checkpoints = await storage.list_checkpoints(workflow_name="multi_step_wf")
        assert len(checkpoints) == 4

    async def test_no_checkpoint_on_cache_hit(self):
        """During replay, cached steps should NOT create additional checkpoints."""
        storage = InMemoryCheckpointStorage()

        @step
        async def compute(x: int) -> int:
            return x + 1

        @built_workflow(checkpoint_storage=storage)
        async def wf(x: int) -> int:
            return await compute(x)

        # First run: 1 per-step + 1 final = 2 checkpoints
        await wf.run(5)
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        assert len(checkpoints) == 2
        ckpt_id = checkpoints[0].checkpoint_id

        # Restore: step replays from cache (no new per-step checkpoint),
        # but final checkpoint still saved = 1 new checkpoint
        await wf.run(checkpoint_id=ckpt_id)
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        assert len(checkpoints) == 3  # 2 from first run + 1 final from restore

    @pytest.mark.parametrize("save_mode", ["inline", "task", "gather"])
    async def test_completed_parallel_step_is_checkpointed_when_sibling_fails(self, save_mode: str):
        """A step that completed before a sibling failed must not run again
        after resume, whatever the checkpoint storage's save timing."""
        runs: Counter[str] = Counter()
        save_started = asyncio.Event()

        class TransientFailure(Exception):
            pass

        class YieldingSaveStorage(InMemoryCheckpointStorage):
            """A storage whose save awaits before writing, as a database-backed one does."""

            async def save(self, checkpoint: WorkflowCheckpoint) -> CheckpointID:  # type: ignore[override]
                async def write() -> CheckpointID:
                    if runs["done"]:
                        save_started.set()
                    await asyncio.sleep(0.01)
                    return await super(YieldingSaveStorage, self).save(checkpoint)

                if save_mode == "task":
                    return await asyncio.create_task(write())
                if save_mode == "gather":
                    return (await asyncio.gather(write()))[0]
                return await write()

        storage = YieldingSaveStorage()

        @step(replay_key=lambda x: "prepare")
        async def prepare(x: int) -> int:
            runs["prepare"] += 1
            return x

        @step(replay_key=lambda x: "done")
        async def done(x: int) -> int:
            runs["done"] += 1
            return x + 1

        @step(replay_key=lambda x: "flaky")
        async def flaky(x: int) -> int:
            runs["flaky"] += 1
            if runs["flaky"] == 1:
                await save_started.wait()
                raise TransientFailure("sibling failure")
            return x + 2

        @built_workflow(checkpoint_storage=storage)
        async def parallel_wf(x: int) -> list[int]:
            a = await prepare(x)
            return list(await asyncio.gather(done(a), flaky(a)))

        with pytest.raises(TransientFailure):
            await parallel_wf.run(0)

        latest = await storage.get_latest(workflow_name="parallel_wf")
        assert latest is not None
        result = await parallel_wf.run(checkpoint_id=latest.checkpoint_id)

        assert result.get_outputs() == [[1, 2]]
        assert runs == Counter({"prepare": 1, "done": 1, "flaky": 2})

    @pytest.mark.parametrize("mutation", ["top_level", "dict", "list"])
    async def test_step_checkpoint_snapshots_state_before_scheduling_save(self, mutation: str) -> None:
        saved_states: list[dict[str, Any]] = []
        done_ready = asyncio.Event()

        class SiblingFailure(Exception):
            pass

        class CapturingStorage(InMemoryCheckpointStorage):
            async def save(self, checkpoint: WorkflowCheckpoint) -> CheckpointID:  # type: ignore[override]
                saved_states.append(dict(checkpoint.state))
                return await super().save(checkpoint)

        storage = CapturingStorage()

        @step(replay_key=lambda x: "done")
        async def done(x: int, ctx: RunContext) -> int:
            ctx.set_state("done", True)
            done_ready.set()
            return x + 1

        @step(replay_key=lambda x: "mutator")
        async def mutator(x: int, ctx: RunContext) -> int:
            await done_ready.wait()
            if mutation == "dict":
                ctx.get_state("nested")["details"]["unfinished"] = True
            elif mutation == "list":
                ctx.get_state("nested")["items"].append("unfinished")
            else:
                ctx.set_state("unfinished", True)
            raise SiblingFailure("sibling failure")

        @built_workflow(checkpoint_storage=storage)
        async def parallel_wf(x: int, ctx: RunContext) -> list[int]:
            ctx.set_state("nested", {"details": {}, "items": []})
            return list(await asyncio.gather(done(x), mutator(x)))

        with pytest.raises(SiblingFailure):
            await parallel_wf.run(0)

        done_checkpoints = [state for state in saved_states if state.get("done")]
        assert done_checkpoints
        assert all("unfinished" not in state for state in done_checkpoints)
        assert all(state["nested"] == {"details": {}, "items": []} for state in done_checkpoints)
        persisted = await storage.list_checkpoints(workflow_name="parallel_wf")
        assert persisted
        assert all(checkpoint.state["nested"] == {"details": {}, "items": []} for checkpoint in persisted)

    @pytest.mark.parametrize("cancel_mode", ["cancel", "timeout"])
    @pytest.mark.parametrize("phase", ["step", "failure", "pause"])
    async def test_caller_cancellation_skips_checkpoint_save_from_step_finishing_during_teardown(
        self, cancel_mode: str, phase: str
    ):
        step_started = asyncio.Event()
        step_finished = asyncio.Event()
        workflow_finished = asyncio.Event()
        release_step = asyncio.Event()
        release_save = asyncio.Event()

        class BlockingSaveStorage(InMemoryCheckpointStorage):
            async def save(self, checkpoint: WorkflowCheckpoint) -> CheckpointID:
                await release_save.wait()
                return await super().save(checkpoint)

        storage = BlockingSaveStorage()

        @step(replay_key=lambda: "complete")
        async def complete() -> int:
            step_started.set()
            try:
                await release_step.wait()
            except asyncio.CancelledError:
                # A step may finish cooperative cleanup and return a result.
                step_finished.set()
            return 1

        @step(replay_key=lambda: "interrupt")
        async def interrupt(ctx: RunContext) -> int:
            await step_started.wait()
            if phase == "failure":
                raise RuntimeError("sibling failure")
            return await ctx.request_info("continue?", int, request_id="continue")

        @built_workflow(checkpoint_storage=storage)
        async def wf(_: int) -> int | list[int]:
            try:
                if phase == "step":
                    return await complete()
                return list(await asyncio.gather(complete(), interrupt()))
            finally:
                workflow_finished.set()

        run_task = asyncio.ensure_future(wf.run(0))
        cancellation_task = run_task
        expected_error: type[BaseException]
        try:
            await asyncio.wait_for(step_started.wait(), timeout=5)
            if phase != "step":
                await asyncio.wait_for(workflow_finished.wait(), timeout=5)
            if cancel_mode == "timeout":
                cancellation_task = asyncio.ensure_future(asyncio.wait_for(run_task, timeout=0.01))
                expected_error = asyncio.TimeoutError
            else:
                run_task.cancel()
                expected_error = asyncio.CancelledError

            finished, _ = await asyncio.wait({cancellation_task}, timeout=1)
            assert cancellation_task in finished, "A checkpoint save created during teardown blocked cancellation"
            with pytest.raises(expected_error):
                await cancellation_task
            assert run_task.cancelled()
            assert step_finished.is_set()
            assert await storage.list_checkpoints(workflow_name="wf") == []
        finally:
            release_step.set()
            release_save.set()
            await asyncio.gather(cancellation_task, run_task, return_exceptions=True)

    @pytest.mark.parametrize("save_mode", ["inline", "task", "gather"])
    @pytest.mark.parametrize("cancel_mode", ["cancel", "timeout"])
    @pytest.mark.parametrize("phase", ["step", "failure", "pause"])
    async def test_caller_can_cancel_in_flight_checkpoint_save(self, save_mode: str, cancel_mode: str, phase: str):
        save_started = asyncio.Event()
        release_save = asyncio.Event()
        save_finished = asyncio.Event()
        workflow_finished = asyncio.Event()

        class BlockingSaveStorage(InMemoryCheckpointStorage):
            async def save(self, checkpoint: WorkflowCheckpoint) -> CheckpointID:
                async def write() -> CheckpointID:
                    save_started.set()
                    try:
                        await release_save.wait()
                        return await super(BlockingSaveStorage, self).save(checkpoint)
                    finally:
                        save_finished.set()

                if save_mode == "task":
                    return await asyncio.create_task(write())
                if save_mode == "gather":
                    return (await asyncio.gather(write()))[0]
                return await write()

        storage = BlockingSaveStorage()

        @step(replay_key=lambda value: "complete")
        async def complete(value: int) -> int:
            return value + 1

        @step(replay_key=lambda: "interrupt")
        async def interrupt(ctx: RunContext) -> int:
            await save_started.wait()
            if phase == "failure":
                raise RuntimeError("sibling failure")
            return await ctx.request_info("continue?", int, request_id="continue")

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: int) -> int | list[int]:
            try:
                if phase == "step":
                    return await complete(value)
                return list(await asyncio.gather(complete(value), interrupt()))
            finally:
                workflow_finished.set()

        run_task = asyncio.ensure_future(wf.run(0))
        cancellation_task = run_task
        expected_error: type[BaseException]
        try:
            await asyncio.wait_for(save_started.wait(), timeout=5)
            if phase != "step":
                await asyncio.wait_for(workflow_finished.wait(), timeout=5)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            if cancel_mode == "timeout":
                cancellation_task = asyncio.ensure_future(asyncio.wait_for(run_task, timeout=0.01))
                expected_error = asyncio.TimeoutError
            else:
                run_task.cancel()
                expected_error = asyncio.CancelledError

            finished, _ = await asyncio.wait({cancellation_task}, timeout=1)
            assert cancellation_task in finished, "Caller cancellation is blocked by the checkpoint save"
            with pytest.raises(expected_error):
                await cancellation_task

            assert run_task.cancelled()
            assert save_finished.is_set()
            assert await storage.list_checkpoints(workflow_name="wf") == []
        finally:
            release_save.set()
            await asyncio.gather(cancellation_task, run_task, return_exceptions=True)

    async def test_caller_cancellation_before_save_starts_closes_storage_coroutine(
        self, recwarn: pytest.WarningsRecorder
    ):
        storage = InMemoryCheckpointStorage()
        run_task: asyncio.Future[Any] | None = None

        @step(replay_key=lambda: "complete")
        async def complete() -> int:
            assert run_task is not None
            run_task.cancel()
            return 1

        @built_workflow(checkpoint_storage=storage)
        async def wf(_: int) -> int:
            return await complete()

        run_task = asyncio.ensure_future(wf.run(0))
        with pytest.raises(asyncio.CancelledError):
            await run_task
        run_task = None
        # Let task completion callbacks run before checking coroutine ownership.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        gc.collect()
        assert not [warning for warning in recwarn if "was never awaited" in str(warning.message)]
        assert await storage.list_checkpoints(workflow_name="wf") == []

    async def test_double_caller_cancellation_drains_checkpoint_save_and_background_tasks(self):
        save_started = asyncio.Event()
        release_save = asyncio.Event()
        save_finished = asyncio.Event()
        save_cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()
        background_started = asyncio.Event()
        background_finished = asyncio.Event()
        background_tasks: list[asyncio.Task[None]] = []

        class BlockingSaveStorage(InMemoryCheckpointStorage):
            async def save(self, checkpoint: WorkflowCheckpoint) -> CheckpointID:
                save_started.set()
                try:
                    await release_save.wait()
                    return await super().save(checkpoint)
                finally:
                    save_cleanup_started.set()
                    try:
                        await release_cleanup.wait()
                    finally:
                        save_finished.set()

        storage = BlockingSaveStorage()

        @step(replay_key=lambda value: "complete")
        async def complete(value: int) -> int:
            return value + 1

        async def background() -> None:
            background_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                background_finished.set()

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: int) -> int:
            background_tasks.append(asyncio.create_task(background()))
            await background_started.wait()
            return await complete(value)

        run_task = asyncio.ensure_future(wf.run(0))
        try:
            await asyncio.wait_for(save_started.wait(), timeout=5)
            run_task.cancel()
            await asyncio.wait_for(save_cleanup_started.wait(), timeout=5)
            run_task.cancel()
            release_cleanup.set()

            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(run_task, timeout=5)
            await asyncio.wait_for(save_finished.wait(), timeout=5)
            assert background_finished.is_set()
            assert all(task.done() for task in background_tasks)
            assert await storage.list_checkpoints(workflow_name="wf") == []
        finally:
            release_save.set()
            release_cleanup.set()
            for task in background_tasks:
                task.cancel()
            await asyncio.gather(run_task, *background_tasks, return_exceptions=True)

    async def test_pause_sibling_cancellation_preserves_in_flight_checkpoint(self):
        save_started = asyncio.Event()
        release_save = asyncio.Event()
        pause_requested = asyncio.Event()
        cancellation_raised = asyncio.Event()
        save_cancelled = False

        class BlockingSaveStorage(InMemoryCheckpointStorage):
            async def save(self, checkpoint: WorkflowCheckpoint) -> CheckpointID:
                nonlocal save_cancelled
                save_started.set()
                try:
                    await release_save.wait()
                except asyncio.CancelledError:
                    save_cancelled = True
                    raise
                return await super().save(checkpoint)

        storage = BlockingSaveStorage()

        @step(replay_key=lambda: "complete")
        async def complete() -> int:
            return 1

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await save_started.wait()
            pause_requested.set()
            return await ctx.request_info("continue?", int, request_id="continue")

        @step(replay_key=lambda: "cancel")
        async def cancel() -> None:
            await pause_requested.wait()
            await asyncio.sleep(0)
            cancellation_raised.set()
            raise asyncio.CancelledError("sibling cancellation")

        @built_workflow(checkpoint_storage=storage)
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(complete(), ask(), cancel()))

        async def release_after_settlement_starts() -> None:
            await cancellation_raised.wait()
            await asyncio.sleep(0)
            release_save.set()

        release_task = asyncio.create_task(release_after_settlement_starts())
        try:
            # Cancellation messages are not preserved consistently across supported Python versions.
            with pytest.raises(asyncio.CancelledError):
                await wf.run(0)
        finally:
            release_save.set()
            await release_task

        assert not save_cancelled
        assert len(await storage.list_checkpoints(workflow_name="wf")) == 1

    async def test_second_cancellation_during_pause_settlement_finishes_save(self):
        save_started = asyncio.Event()
        release_save = asyncio.Event()
        pause_requested = asyncio.Event()
        cancellation_raised = asyncio.Event()
        save_finished = asyncio.Event()
        save_cancelled = False

        class BlockingSaveStorage(InMemoryCheckpointStorage):
            async def save(self, checkpoint: WorkflowCheckpoint) -> CheckpointID:
                nonlocal save_cancelled
                save_started.set()
                try:
                    await release_save.wait()
                except asyncio.CancelledError:
                    save_cancelled = True
                    raise
                finally:
                    save_finished.set()
                return await super().save(checkpoint)

        storage = BlockingSaveStorage()

        @step(replay_key=lambda: "complete")
        async def complete() -> int:
            return 1

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await save_started.wait()
            pause_requested.set()
            return await ctx.request_info("continue?", int, request_id="continue")

        @step(replay_key=lambda: "cancel")
        async def cancel() -> None:
            await pause_requested.wait()
            await asyncio.sleep(0)
            cancellation_raised.set()
            raise asyncio.CancelledError("sibling cancellation")

        @built_workflow(checkpoint_storage=storage)
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(complete(), ask(), cancel()))

        run_task = asyncio.ensure_future(wf.run(0))
        try:
            await asyncio.wait_for(cancellation_raised.wait(), timeout=5)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            run_task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(run_task, timeout=5)
            await asyncio.wait_for(save_finished.wait(), timeout=2)
            assert save_cancelled
        finally:
            release_save.set()
            await asyncio.gather(run_task, return_exceptions=True)


# ---------------------------------------------------------------------------
# Step replay identity
# ---------------------------------------------------------------------------


class TestStepReplayIdentity:
    async def test_checkpoint_restore_preserves_concurrent_step_invocations(self):
        storage = InMemoryCheckpointStorage()
        predecessor_started = asyncio.Event()
        release_predecessor = asyncio.Event()
        branch_a_shared_completed = asyncio.Event()
        calls: list[str] = []

        @step(replay_key=lambda value: f"predecessor:{value}")
        async def predecessor(value: str) -> str:
            predecessor_started.set()
            await release_predecessor.wait()
            return value

        @step(replay_key=lambda value: value)
        async def shared_step(value: str) -> str:
            calls.append(value)
            if value == "B":
                release_predecessor.set()
                await branch_a_shared_completed.wait()
            else:
                branch_a_shared_completed.set()
            return f"result:{value}"

        async def branch_a() -> str:
            await predecessor("A")
            return await shared_step("A")

        async def branch_b() -> str:
            await predecessor_started.wait()
            return await shared_step("B")

        @built_workflow(checkpoint_storage=storage)
        async def parallel_workflow(_: str) -> list[str]:
            return list(await asyncio.gather(branch_a(), branch_b()))

        initial = await parallel_workflow.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="parallel_workflow")
        checkpoint = checkpoints[-1]

        replayed = await parallel_workflow.run(checkpoint_id=checkpoint.checkpoint_id)

        assert initial.get_outputs() == [["result:A", "result:B"]]
        assert replayed.get_outputs() == initial.get_outputs()
        assert calls == ["B", "A"]

    async def test_same_named_wrappers_keep_distinct_concurrent_identities(self):
        storage = InMemoryCheckpointStorage()
        predecessor_started = asyncio.Event()
        release_predecessor = asyncio.Event()
        read_completed = asyncio.Event()
        calls: list[str] = []

        @step(replay_key=lambda value: f"predecessor:{value}")
        async def predecessor(value: str) -> str:
            predecessor_started.set()
            await release_predecessor.wait()
            return value

        @step(name="authorization", replay_key=lambda value: f"read:{value}")
        async def read_check(value: str) -> str:
            calls.append("read")
            read_completed.set()
            return f"read:{value}"

        @step(name="authorization", replay_key=lambda value: f"delete:{value}")
        async def delete_check(value: str) -> str:
            calls.append("delete")
            release_predecessor.set()
            await read_completed.wait()
            return f"delete:{value}"

        async def branch_a() -> str:
            await predecessor("same")
            return await read_check("same")

        async def branch_b() -> str:
            await predecessor_started.wait()
            return await delete_check("same")

        @built_workflow(checkpoint_storage=storage)
        async def wf(_: str) -> list[str]:
            return list(await asyncio.gather(branch_a(), branch_b()))

        initial = await wf.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        replayed = await wf.run(checkpoint_id=checkpoints[-1].checkpoint_id)

        assert initial.get_outputs() == [["read:same", "delete:same"]]
        assert replayed.get_outputs() == initial.get_outputs()
        assert calls == ["delete", "read"]

    async def test_factory_generated_wrappers_use_canonical_default_identity(self):
        storage = InMemoryCheckpointStorage()
        _factory_step_calls.clear()

        def make_step(label: str) -> StepWrapper[str]:
            async def generated(value: str, label: str = label) -> str:
                _factory_step_calls.append(label)
                return f"{label}:{value}"

            return step(name="generated")(generated)

        first = make_step("first")
        second = make_step("second")

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: str) -> list[str]:
            return list(await asyncio.gather(first(value), second(value)))

        initial = await wf.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        replayed = await wf.run(checkpoint_id=checkpoints[-1].checkpoint_id)

        assert initial.get_outputs() == [["first:input", "second:input"]]
        assert replayed.get_outputs() == initial.get_outputs()
        assert _factory_step_calls == ["first", "second"]

    async def test_factory_generated_wrappers_with_opaque_state_require_replay_key(self):
        @dataclass
        class Token:
            label: str

        calls: list[str] = []

        def make_step(token: Token) -> StepWrapper[str]:
            async def generated(value: str) -> str:
                calls.append(token.label)
                return f"{token.label}:{value}"

            return step(name="generated")(generated)

        first = make_step(Token("first"))
        second = make_step(Token("second"))

        @built_workflow
        async def wf(value: str) -> list[str]:
            return list(await asyncio.gather(first(value), second(value)))

        with pytest.raises(ValueError, match="replay_key"):
            await wf.run("input")

        assert calls == []

    async def test_factory_generated_wrappers_with_opaque_state_replay_with_explicit_keys(self):
        @dataclass
        class Token:
            label: str

        storage = InMemoryCheckpointStorage()
        calls: list[str] = []

        def make_step(token: Token) -> StepWrapper[str]:
            async def generated(value: str) -> str:
                calls.append(token.label)
                return f"{token.label}:{value}"

            return step(name="generated", replay_key=lambda _value: token.label)(generated)

        first = make_step(Token("first"))
        second = make_step(Token("second"))

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: str) -> list[str]:
            return list(await asyncio.gather(first(value), second(value)))

        initial = await wf.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        replayed = await wf.run(checkpoint_id=checkpoints[-1].checkpoint_id)

        assert initial.get_outputs() == [["first:input", "second:input"]]
        assert replayed.get_outputs() == initial.get_outputs()
        assert calls == ["first", "second"]

    async def test_identical_generated_wrappers_do_not_cross_workflows(self):
        first_storage = InMemoryCheckpointStorage()
        second_storage = InMemoryCheckpointStorage()
        _factory_step_calls.clear()

        def make_step() -> StepWrapper[str]:
            async def generated(value: str) -> str:
                _factory_step_calls.append(value)
                return value

            return step(name="generated")(generated)

        first = make_step()
        second = make_step()

        @built_workflow(name="first_wf", checkpoint_storage=first_storage)
        async def first_wf(value: str) -> str:
            return await first(value)

        @built_workflow(name="second_wf", checkpoint_storage=second_storage)
        async def second_wf(value: str) -> str:
            return await second(value)

        first_initial = await first_wf.run("first")
        second_initial = await second_wf.run("second")
        first_checkpoints = await first_storage.list_checkpoints(workflow_name="first_wf")
        second_checkpoints = await second_storage.list_checkpoints(workflow_name="second_wf")
        first_replayed = await first_wf.run(checkpoint_id=first_checkpoints[-1].checkpoint_id)
        second_replayed = await second_wf.run(checkpoint_id=second_checkpoints[-1].checkpoint_id)

        assert first_replayed.get_outputs() == first_initial.get_outputs() == ["first"]
        assert second_replayed.get_outputs() == second_initial.get_outputs() == ["second"]
        assert _factory_step_calls == ["first", "second"]

    async def test_cyclic_arguments_use_sequential_fallback(self):
        call_count = 0

        @step
        async def count_items(items: list[Any]) -> int:
            nonlocal call_count
            call_count += 1
            return len(items)

        @built_workflow
        async def wf(items: list[Any]) -> int:
            return await count_items(items)

        cyclic: list[Any] = []
        cyclic.append(cyclic)
        result = await wf.run(cyclic)

        assert result.get_outputs() == [1]
        assert call_count == 1

    async def test_cyclic_concurrent_arguments_require_replay_key(self):
        call_count = 0

        @step
        async def count_items(items: list[Any]) -> int:
            nonlocal call_count
            call_count += 1
            return len(items)

        @built_workflow
        async def wf(items: list[Any]) -> int:
            return (await asyncio.gather(count_items(items)))[0]

        cyclic: list[Any] = []
        cyclic.append(cyclic)

        with pytest.raises(ValueError, match="replay_key"):
            await wf.run(cyclic)

        assert call_count == 0

    async def test_mutated_workflow_input_keeps_original_replay_identity(self):
        storage = InMemoryCheckpointStorage()

        @step
        async def mutate(items: list[str]) -> list[str]:
            items.append("mutated")
            return items

        @built_workflow(checkpoint_storage=storage)
        async def wf(items: list[str]) -> list[str]:
            return await mutate(items)

        message = ["original"]
        initial = await wf.run(message)
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        replayed = await wf.run(checkpoint_id=checkpoints[-1].checkpoint_id)

        assert message == ["original", "mutated"]
        assert initial.get_outputs() == [["original", "mutated"]]
        assert replayed.get_outputs() == initial.get_outputs()
        assert len([event for event in replayed if event.type == "executor_bypassed"]) == 1

    async def test_intermediate_checkpoint_does_not_cross_branches(self):
        storage = InMemoryCheckpointStorage()
        release_branch_a = asyncio.Event()
        branch_b_returned = asyncio.Event()
        calls: list[str] = []

        @step(replay_key=lambda value: value)
        async def shared_step(value: str) -> str:
            calls.append(value)
            return f"result:{value}"

        async def branch_a() -> str:
            await release_branch_a.wait()
            return await shared_step("A")

        async def branch_b() -> str:
            result = await shared_step("B")
            branch_b_returned.set()
            return result

        @built_workflow(checkpoint_storage=storage)
        async def parallel_workflow(_: str) -> list[str]:
            return list(await asyncio.gather(branch_a(), branch_b()))

        initial_task = asyncio.ensure_future(parallel_workflow.run("input"))
        await branch_b_returned.wait()
        intermediate = await storage.get_latest(workflow_name="parallel_workflow")
        assert intermediate is not None

        release_branch_a.set()
        initial = await initial_task
        replayed = await parallel_workflow.run(checkpoint_id=intermediate.checkpoint_id)

        assert initial.get_outputs() == [["result:A", "result:B"]]
        assert replayed.get_outputs() == initial.get_outputs()
        assert calls == ["B", "A", "A"]

    async def test_repeated_automatic_identity_uses_occurrences(self):
        storage = InMemoryCheckpointStorage()

        @step
        async def echo(value: str) -> str:
            return value

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: str) -> list[str]:
            return [await echo(value), await echo(value)]

        initial = await wf.run("same")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        checkpoint = checkpoints[-1]
        replayed = await wf.run(checkpoint_id=checkpoint.checkpoint_id)

        assert initial.get_outputs() == [["same", "same"]]
        assert replayed.get_outputs() == initial.get_outputs()
        assert len([event for event in replayed if event.type == "executor_bypassed"]) == 2

    async def test_automatic_identity_normalizes_bound_arguments(self):
        @step
        async def combine(first: int, second: int = 2) -> int:
            return first + second

        positional = combine._get_replay_identity((1,), {})  # pyright: ignore[reportPrivateUsage]
        keyword = combine._get_replay_identity((), {"first": 1, "second": 2})  # pyright: ignore[reportPrivateUsage]

        assert positional == keyword

    async def test_automatic_identity_ignores_explicit_context_keyword(self):
        storage = InMemoryCheckpointStorage()

        @step
        async def use_context(value: str, ctx: RunContext) -> str:
            return f"{value}:{ctx.get_state('marker')}"

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: str, ctx: RunContext) -> str:
            ctx.set_state("marker", "ok")
            return await use_context(value, ctx=ctx)

        initial = await wf.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        checkpoint = checkpoints[-1]
        replayed = await wf.run(checkpoint_id=checkpoint.checkpoint_id)

        assert initial.get_outputs() == ["input:ok"]
        assert replayed.get_outputs() == initial.get_outputs()
        assert len([event for event in replayed if event.type == "executor_bypassed"]) == 1

    async def test_concurrent_opaque_arguments_require_replay_key(self):
        import threading

        call_count = 0

        @step
        async def use_lock(lock: threading.Lock, value: str) -> str:
            nonlocal call_count
            call_count += 1
            return value

        @built_workflow
        async def wf(_: str) -> list[str]:
            return list(
                await asyncio.gather(
                    use_lock(threading.Lock(), "A"),
                    use_lock(threading.Lock(), "B"),
                )
            )

        with pytest.raises(ValueError, match="replay_key"):
            await wf.run("input")

        assert call_count == 0

    async def test_explicit_replay_key_supports_opaque_concurrent_arguments(self):
        import threading

        storage = InMemoryCheckpointStorage()
        calls: list[str] = []

        @step(replay_key=lambda _lock, value: value)
        async def use_lock(lock: threading.Lock, value: str) -> str:
            calls.append(value)
            return value

        @built_workflow(checkpoint_storage=storage)
        async def wf(_: str) -> list[str]:
            return list(
                await asyncio.gather(
                    use_lock(threading.Lock(), "A"),
                    use_lock(threading.Lock(), "B"),
                )
            )

        initial = await wf.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        checkpoint = checkpoints[-1]
        replayed = await wf.run(checkpoint_id=checkpoint.checkpoint_id)

        assert initial.get_outputs() == [["A", "B"]]
        assert replayed.get_outputs() == initial.get_outputs()
        assert calls == ["A", "B"]

    async def test_explicit_replay_key_must_be_non_empty(self):
        @step(replay_key=lambda _value: "")
        async def invalid_key(value: str) -> str:
            return value

        @built_workflow
        async def wf(value: str) -> str:
            return await invalid_key(value)

        with pytest.raises(ValueError, match="non-empty string"):
            await wf.run("input")

    async def test_explicit_replay_key_must_be_unique_per_run(self):
        @step(replay_key=lambda _value: "duplicate")
        async def duplicated(value: str) -> str:
            return value

        @built_workflow
        async def wf(value: str) -> list[str]:
            return [await duplicated(value), await duplicated(value)]

        with pytest.raises(ValueError, match="duplicate replay_key"):
            await wf.run("input")

    async def test_changed_immutable_kwdefault_fails_closed(self):
        storage = InMemoryCheckpointStorage()

        @step(replay_key=lambda value: value)
        async def marker(value: str, *, suffix: bytes = b"A") -> str:
            return f"{value}:{suffix.decode()}"

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: str) -> str:
            return await marker(value)

        initial = await wf.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        checkpoint = checkpoints[-1]
        marker_func = cast(FunctionType, marker._func)  # pyright: ignore[reportPrivateUsage]
        assert marker_func.__kwdefaults__ is not None
        marker_func.__kwdefaults__["suffix"] = b"B"

        with pytest.raises(ValueError, match="not compatible"):
            await wf.run(checkpoint_id=checkpoint.checkpoint_id)

        assert initial.get_outputs() == ["input:A"]

    async def test_changed_step_definition_rejects_versioned_checkpoint(self):
        storage = InMemoryCheckpointStorage()
        _factory_step_calls.clear()

        async def old_marker(value: str) -> str:
            _factory_step_calls.append("old")
            return f"old:{value}"

        async def new_marker(value: str) -> str:
            _factory_step_calls.append("new")
            return f"new:{value}"

        marker = step(name="marker")(old_marker)

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: str) -> str:
            return await marker(value)

        initial = await wf.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        checkpoint = checkpoints[-1]
        old_alias = marker
        marker = step(name="marker")(new_marker)

        with pytest.raises(ValueError, match="not compatible"):
            await wf.run(checkpoint_id=checkpoint.checkpoint_id)

        assert initial.get_outputs() == ["old:input"]
        assert _factory_step_calls == ["old"]
        assert old_alias.name == "marker"

    async def test_rebound_default_change_rejects_versioned_checkpoint(self):
        storage = InMemoryCheckpointStorage()

        async def old_marker(value: str, *, suffix: bytes = b"A") -> str:
            return f"{value}:{suffix.decode()}"

        async def new_marker(value: str, *, suffix: bytes = b"B") -> str:
            return f"{value}:{suffix.decode()}"

        marker = step(name="marker")(old_marker)

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: str) -> str:
            return await marker(value)

        initial = await wf.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        checkpoint = checkpoints[-1]
        old_alias = marker
        marker = step(name="marker")(new_marker)

        with pytest.raises(ValueError, match="not compatible"):
            await wf.run(checkpoint_id=checkpoint.checkpoint_id)

        assert initial.get_outputs() == ["input:A"]
        assert old_alias.name == "marker"

    async def test_rebound_helper_body_rejects_checkpoint(self):
        storage = InMemoryCheckpointStorage()

        @step
        async def marker(value: str) -> str:
            return value

        async def old_helper(value: str) -> str:
            return await marker(value)

        async def new_helper(value: str) -> str:
            return f"{await marker(value)}:changed"

        helper = old_helper

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: str) -> str:
            return await helper(value)

        initial = await wf.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        checkpoint = checkpoints[-1]
        old_alias = helper
        helper = new_helper

        with pytest.raises(ValueError, match="not compatible"):
            await wf.run(checkpoint_id=checkpoint.checkpoint_id)

        assert initial.get_outputs() == ["input"]
        assert old_alias.__name__ == "old_helper"

    async def test_rebound_imported_workflow_helper_rejects_checkpoint(self):
        storage = InMemoryCheckpointStorage()

        @step
        async def marker(value: str) -> str:
            return f"marker:{value}"

        async def old_helper(value: str) -> str:
            return await marker(value)

        async def new_helper(value: str) -> str:
            return f"changed:{await marker(value)}"

        old_helper.__module__ = "external_helpers"
        new_helper.__module__ = "external_helpers"
        helper = old_helper

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: str) -> str:
            return await helper(value)

        initial = await wf.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        checkpoint = checkpoints[-1]
        old_alias = helper
        helper = new_helper

        with pytest.raises(ValueError, match="not compatible"):
            await wf.run(checkpoint_id=checkpoint.checkpoint_id)

        assert initial.get_outputs() == ["marker:input"]
        assert old_alias.__name__ == "old_helper"

    async def test_rebound_step_helper_body_rejects_checkpoint(self):
        storage = InMemoryCheckpointStorage()

        async def old_helper(value: str) -> str:
            return f"old:{value}"

        async def new_helper(value: str) -> str:
            return f"new:{value}"

        helper = old_helper

        @step(replay_key=lambda value: value)
        async def marker(value: str) -> str:
            return await helper(value)

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: str) -> str:
            return await marker(value)

        initial = await wf.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        checkpoint = checkpoints[-1]
        old_alias = helper
        helper = new_helper

        with pytest.raises(ValueError, match="not compatible"):
            await wf.run(checkpoint_id=checkpoint.checkpoint_id)

        assert initial.get_outputs() == ["old:input"]
        assert old_alias.__name__ == "old_helper"

    async def test_rebound_imported_step_helper_rejects_checkpoint(self):
        storage = InMemoryCheckpointStorage()

        async def old_helper(value: str) -> str:
            return f"old:{value}"

        async def new_helper(value: str) -> str:
            return f"new:{value}"

        old_helper.__module__ = "external_steps"
        new_helper.__module__ = "external_steps"
        helper = old_helper

        async def marker_func(value: str) -> str:
            return await helper(value)

        marker_func.__module__ = "external_steps"
        imported_marker = step(replay_key=lambda value: value)(marker_func)

        @built_workflow(checkpoint_storage=storage)
        async def wf(value: str) -> str:
            return await imported_marker(value)

        initial = await wf.run("input")
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        checkpoint = checkpoints[-1]
        old_alias = helper
        helper = new_helper

        with pytest.raises(ValueError, match="not compatible"):
            await wf.run(checkpoint_id=checkpoint.checkpoint_id)

        assert initial.get_outputs() == ["old:input"]
        assert old_alias.__name__ == "old_helper"

    async def test_nested_helper_rebound_global_step_rejects_checkpoint(self):
        storage = InMemoryCheckpointStorage()

        @step(name="old")
        async def old_step(value: int) -> int:
            return value + 1

        @step(name="new")
        async def new_step(value: int) -> int:
            return value + 100

        globals()["nested_current_step"] = old_step
        try:

            @built_workflow(checkpoint_storage=storage)
            async def wf(value: int) -> int:
                async def nested_helper() -> int:
                    return await nested_current_step(value)  # type: ignore[name-defined]  # pyright: ignore[reportUndefinedVariable]  # ty: ignore[unresolved-reference]  # noqa: F821

                return await nested_helper()

            initial = await wf.run(1)
            checkpoints = await storage.list_checkpoints(workflow_name="wf")
            checkpoint = checkpoints[-1]
            globals()["nested_current_step"] = new_step

            with pytest.raises(ValueError, match="not compatible"):
                await wf.run(checkpoint_id=checkpoint.checkpoint_id)
        finally:
            del globals()["nested_current_step"]

        assert initial.get_outputs() == [2]

    async def test_mutable_step_result_isolated_across_response_replay(self):
        _factory_step_calls.clear()

        @step
        async def create_items() -> list[str]:
            _factory_step_calls.append("create")
            return []

        @built_workflow
        async def wf(_: str, ctx: RunContext) -> list[str]:
            items = await create_items()
            items.append("after")
            await ctx.request_info("continue", response_type=str, request_id="continue")
            return items

        interrupted = await wf.run("input")
        assert interrupted.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        resumed = await wf.run(responses={"continue": "yes"})

        assert resumed.get_outputs() == [["after"]]
        assert _factory_step_calls == ["create"]

    async def test_completed_event_isolated_from_mutable_result(self):
        @step
        async def create_items() -> list[str]:
            return []

        @built_workflow
        async def wf(_: str) -> list[str]:
            items = await create_items()
            items.append("after")
            return items

        result = await wf.run("input")
        completed = [event for event in result if event.type == "executor_completed"]

        assert result.get_outputs() == [["after"]]
        assert len(completed) == 1
        assert completed[0].data == []

    async def test_non_deepcopyable_result_succeeds_without_replay(self):
        import threading

        @step
        async def create_lock() -> threading.Lock:
            return threading.Lock()

        @built_workflow
        async def wf(_: str) -> threading.Lock:
            return await create_lock()

        result = await wf.run("input")
        lock = result.get_outputs()[0]

        assert lock.acquire(blocking=False) is True
        lock.release()

    async def test_non_deepcopyable_result_rejects_checkpointing(self):
        import threading

        storage = InMemoryCheckpointStorage()

        @step
        async def create_lock() -> threading.Lock:
            return threading.Lock()

        @built_workflow(checkpoint_storage=storage)
        async def wf(_: str) -> threading.Lock:
            return await create_lock()

        with pytest.raises(ValueError, match="Cannot checkpoint"):
            await wf.run("input")

    async def test_legacy_checkpoint_replays_sequential_step(self):
        from agent_framework import WorkflowCheckpoint

        storage = InMemoryCheckpointStorage()
        call_count = 0

        @step
        async def compute(value: int) -> int:
            nonlocal call_count
            call_count += 1
            return value + 1

        @built_workflow(name="legacy_wf", checkpoint_storage=storage)
        async def wf(value: int) -> int:
            return await compute(value)

        checkpoint = WorkflowCheckpoint(
            workflow_name="legacy_wf",
            graph_signature_hash=wf._legacy_graph_signature_hash,  # pyright: ignore[reportPrivateUsage]
            state={
                "_step_cache": {"compute::0": 6},
                "_step_cache_auto_request_info_counts": {"compute::0": 0},
                "_original_message": 5,
            },
        )
        checkpoint_id = await storage.save(checkpoint)

        replayed = await wf.run(checkpoint_id=checkpoint_id)

        assert replayed.get_outputs() == [6]
        assert call_count == 0

    async def test_legacy_checkpoint_rejects_concurrent_cache_hit(self):
        from agent_framework import WorkflowCheckpoint

        storage = InMemoryCheckpointStorage()

        @step
        async def shared_step(value: str) -> str:
            return f"result:{value}"

        @built_workflow(name="legacy_parallel", checkpoint_storage=storage)
        async def wf(_: str) -> list[str]:
            return list(await asyncio.gather(shared_step("A"), shared_step("B")))

        checkpoint = WorkflowCheckpoint(
            workflow_name="legacy_parallel",
            graph_signature_hash=wf._legacy_graph_signature_hash,  # pyright: ignore[reportPrivateUsage]
            state={
                "_step_cache": {"shared_step::0": "result:B"},
                "_step_cache_auto_request_info_counts": {"shared_step::0": 0},
                "_original_message": "input",
            },
        )
        checkpoint_id = await storage.save(checkpoint)

        with pytest.raises(ValueError, match="legacy order-based cache entry"):
            await wf.run(checkpoint_id=checkpoint_id)

    async def test_legacy_checkpoint_rejects_root_hit_while_child_is_active(self):
        from agent_framework import WorkflowCheckpoint

        storage = InMemoryCheckpointStorage()
        child_started = asyncio.Event()
        release_child = asyncio.Event()

        @step
        async def shared_step(value: str) -> str:
            return f"result:{value}"

        async def active_child() -> None:
            child_started.set()
            await release_child.wait()

        @built_workflow(name="legacy_root_parallel", checkpoint_storage=storage)
        async def wf(_: str) -> str:
            child = asyncio.create_task(active_child())
            await child_started.wait()
            try:
                return await shared_step("root")
            finally:
                release_child.set()
                await child

        checkpoint = WorkflowCheckpoint(
            workflow_name="legacy_root_parallel",
            graph_signature_hash=wf._legacy_graph_signature_hash,  # pyright: ignore[reportPrivateUsage]
            state={
                "_step_cache": {"shared_step::0": "result:branch"},
                "_step_cache_auto_request_info_counts": {"shared_step::0": 0},
                "_original_message": "input",
            },
        )
        checkpoint_id = await storage.save(checkpoint)

        with pytest.raises(ValueError, match="legacy order-based cache entry"):
            await wf.run(checkpoint_id=checkpoint_id)

    async def test_legacy_sequential_replay_ignores_unrelated_caller_task(self):
        from agent_framework import WorkflowCheckpoint

        storage = InMemoryCheckpointStorage()
        workflow_waiting = asyncio.Event()
        release_workflow = asyncio.Event()
        release_unrelated = asyncio.Event()

        @step
        async def compute(value: int) -> int:
            return value + 1

        @built_workflow(name="legacy_sequential", checkpoint_storage=storage)
        async def wf(value: int) -> int:
            workflow_waiting.set()
            await release_workflow.wait()
            return await compute(value)

        checkpoint = WorkflowCheckpoint(
            workflow_name="legacy_sequential",
            graph_signature_hash=wf._legacy_graph_signature_hash,  # pyright: ignore[reportPrivateUsage]
            state={
                "_step_cache": {"compute::0": 6},
                "_step_cache_auto_request_info_counts": {"compute::0": 0},
                "_original_message": 5,
            },
        )
        checkpoint_id = await storage.save(checkpoint)
        loop = asyncio.get_running_loop()
        original_factory = loop.get_task_factory()

        replay_task = asyncio.ensure_future(wf.run(checkpoint_id=checkpoint_id))
        await workflow_waiting.wait()
        unrelated_task = asyncio.create_task(release_unrelated.wait())
        release_workflow.set()
        replayed = await replay_task

        assert replayed.get_outputs() == [6]
        assert loop.get_task_factory() is original_factory

        release_unrelated.set()
        await unrelated_task

    async def test_task_tracking_preserves_existing_loop_factory(self):
        loop = asyncio.get_running_loop()
        original_factory = loop.get_task_factory()
        created_tasks: list[asyncio.Future[Any]] = []

        def custom_factory(
            task_loop: asyncio.AbstractEventLoop,
            coro: Any,
            **kwargs: Any,
        ) -> asyncio.Future[Any]:
            task = asyncio.Task(coro, loop=task_loop, **kwargs)
            created_tasks.append(task)
            return task

        loop.set_task_factory(custom_factory)
        try:

            @step
            async def compute(value: int) -> int:
                return value + 1

            @built_workflow
            async def wf(value: int) -> int:
                return (await asyncio.gather(compute(value)))[0]

            result = await wf.run(1)

            assert result.get_outputs() == [2]
            assert created_tasks
            assert loop.get_task_factory() is custom_factory
        finally:
            loop.set_task_factory(original_factory)

    @pytest.mark.skipif(not hasattr(asyncio, "eager_task_factory"), reason="Eager task factory is Python >= 3.12")
    async def test_eager_task_factory_preserves_concurrent_replay_guard(self):
        import threading

        loop = asyncio.get_running_loop()
        original_factory = loop.get_task_factory()
        calls = 0

        @step
        async def use_lock(lock: threading.Lock) -> str:
            nonlocal calls
            calls += 1
            return "done"

        @built_workflow
        async def wf(_: str) -> str:
            return (await asyncio.gather(use_lock(threading.Lock())))[0]

        loop.set_task_factory(cast(Any, asyncio).eager_task_factory)
        try:
            with pytest.raises(ValueError, match="replay_key"):
                await wf.run("input")
        finally:
            loop.set_task_factory(original_factory)

        assert calls == 0

    @pytest.mark.skipif(not hasattr(asyncio, "eager_task_factory"), reason="Eager task factory is Python >= 3.12")
    async def test_eager_task_factory_registers_pause_owned_child_before_step_entry(self):
        loop = asyncio.get_running_loop()
        original_factory = loop.get_task_factory()
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        release_sibling = asyncio.Event()
        child_started = asyncio.Event()

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("continue?", int, request_id="r")

        @step(replay_key=lambda: "child")
        async def child() -> None:
            child_started.set()
            raise RuntimeError("boom")

        @step(replay_key=lambda: "sibling")
        async def sibling() -> str:
            sibling_started.set()
            await release_sibling.wait()
            await asyncio.create_task(child())
            return "unreachable"

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), sibling()))

        loop.set_task_factory(cast(Any, asyncio).eager_task_factory)
        try:
            run_task = asyncio.ensure_future(wf.run(1))
            await interrupting.wait()
            release_sibling.set()

            with pytest.raises(RuntimeError, match="boom"):
                await asyncio.wait_for(run_task, timeout=5)
        finally:
            loop.set_task_factory(original_factory)

        assert child_started.is_set()

    async def test_versioned_identity_precedes_unrelated_legacy_entry(self):
        from agent_framework import WorkflowCheckpoint

        storage = InMemoryCheckpointStorage()
        calls: list[str] = []

        @step(replay_key=lambda value: value)
        async def mixed(value: str) -> str:
            calls.append(value)
            return f"live:{value}"

        @built_workflow(name="mixed_wf", checkpoint_storage=storage)
        async def wf(_: str) -> str:
            return (await asyncio.gather(mixed("child")))[0]

        replay_identity = mixed._get_replay_identity(("child",), {})  # pyright: ignore[reportPrivateUsage]
        assert replay_identity is not None
        identity_kind, identity = replay_identity
        assert identity_kind == "explicit"
        key_ctx = _RunContext("mixed_wf")
        versioned_key = key_ctx._get_explicit_step_cache_key(  # pyright: ignore[reportPrivateUsage]
            "mixed",
            mixed._wrapper_source_identity,  # pyright: ignore[reportPrivateUsage]
            identity,
        )
        checkpoint = WorkflowCheckpoint(
            workflow_name="mixed_wf",
            graph_signature_hash=wf._legacy_graph_signature_hash,  # pyright: ignore[reportPrivateUsage]
            state={
                "_step_cache": {
                    "mixed::0": "legacy:other-call",
                    versioned_key: "cached:child",
                },
                "_step_cache_auto_request_info_counts": {
                    "mixed::0": 0,
                    versioned_key: 0,
                },
                "_original_message": "input",
            },
        )
        checkpoint_id = await storage.save(checkpoint)

        replayed = await wf.run(checkpoint_id=checkpoint_id)

        assert replayed.get_outputs() == ["cached:child"]
        assert calls == []


# ---------------------------------------------------------------------------
# Branching / control flow
# ---------------------------------------------------------------------------


class TestControlFlow:
    async def test_if_else_branching(self):
        @dataclass
        class Classification:
            is_spam: bool

        @step
        async def classify(text: str) -> Classification:
            return Classification(is_spam="spam" in text.lower())

        @step
        async def process_normal(text: str) -> str:
            return f"processed: {text}"

        @step
        async def quarantine(text: str) -> str:
            return f"quarantined: {text}"

        @built_workflow
        async def email_pipeline(email: str) -> str:
            cl = await classify(email)
            if cl.is_spam:
                result = await quarantine(email)
            else:
                result = await process_normal(email)
            return result

        result_spam = await email_pipeline.run("Buy spam now!")
        assert result_spam.get_outputs() == ["quarantined: Buy spam now!"]

        result_normal = await email_pipeline.run("Hello friend")
        assert result_normal.get_outputs() == ["processed: Hello friend"]


# ---------------------------------------------------------------------------
# Nested workflow calls
# ---------------------------------------------------------------------------


class TestNestedWorkflows:
    async def test_nested_workflow_as_task(self):
        @step
        async def step_a(x: int) -> int:
            return x + 1

        @built_workflow
        async def inner_wf(x: int) -> int:
            return await step_a(x)

        @step
        async def call_inner(x: int) -> int:
            result = await inner_wf.run(x)
            return result.get_outputs()[0]

        @built_workflow
        async def outer_wf(x: int) -> int:
            return await call_inner(x)

        result = await outer_wf.run(5)
        assert result.get_outputs() == [6]


# ---------------------------------------------------------------------------
# as_agent()
# ---------------------------------------------------------------------------


class TestAsAgent:
    async def test_as_agent_returns_agent(self):
        @built_workflow
        async def wf(x: int) -> str:
            return f"result: {x}"

        agent = wf.as_agent()
        assert agent.name == "wf"

    async def test_as_agent_custom_name(self):
        @built_workflow
        async def wf(x: int) -> int:
            return x

        agent = wf.as_agent(name="my_agent")
        assert agent.name == "my_agent"

    async def test_as_agent_run(self):
        @built_workflow
        async def wf(x: int) -> int:
            return await add_one(x)

        agent = wf.as_agent()
        response = await agent.run(10)
        assert response.text == "11"

    async def test_as_agent_run_streaming(self):
        @built_workflow
        async def wf(x: int) -> str:
            return f"result: {x}"

        agent = wf.as_agent()
        stream = agent.run(10, stream=True)
        updates: list[AgentResponseUpdate] = []
        async for update in stream:
            updates.append(update)
        assert len(updates) == 1
        assert updates[0].text == "result: 10"

        response = await stream.get_final_response()
        assert len(response.messages) >= 1

    @pytest.mark.parametrize("consume", ["none", "first", "all"])
    async def test_as_agent_stream_close_releases_workflow(self, consume: str):
        @built_workflow
        async def wf(x: int) -> str:
            return f"result: {x}"

        agent = wf.as_agent()
        stream = agent.run(1, stream=True)
        if consume == "first":
            assert (await anext(stream)).text == "result: 1"
        elif consume == "all":
            assert (await stream.get_final_response()).text == "result: 1"

        await stream.close()
        assert (await agent.run(2)).text == "result: 2"

        # Closing an old stream again must not release a newer run's guard.
        next_stream = agent.run(3, stream=True)
        try:
            await stream.close()
            with pytest.raises(RuntimeError, match="already running"):
                await agent.run(4)
            assert (await next_stream.get_final_response()).text == "result: 3"
        finally:
            await next_stream.close()

    @pytest.mark.parametrize("cancel", [False, True])
    async def test_as_agent_stream_failure_releases_workflow(self, cancel: bool):
        started = asyncio.Event()
        stopped = asyncio.Event()

        @built_workflow
        async def wf(x: int) -> str:
            if x == 1:
                try:
                    started.set()
                    if cancel:
                        await asyncio.Event().wait()
                    raise ValueError("workflow failure")
                finally:
                    stopped.set()
            return f"result: {x}"

        agent = wf.as_agent()
        stream = agent.run(1, stream=True)
        pull = asyncio.create_task(anext(stream))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            if cancel:
                pull.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pull
            else:
                with pytest.raises(ValueError, match="workflow failure"):
                    await pull
            assert stopped.is_set()
            await stream.close()
            assert (await agent.run(2)).text == "result: 2"
        finally:
            if not pull.done():
                pull.cancel()
                with suppress(asyncio.CancelledError):
                    await pull
            await stream.close()

    async def test_as_agent_has_id_and_description(self):
        @built_workflow(description="A test workflow")
        async def wf(x: int) -> int:
            return x

        agent = wf.as_agent(name="my_agent")
        assert agent.id == "FunctionalWorkflowAgent_my_agent"
        assert agent.description == "A test workflow"

    async def test_as_agent_implements_supports_agent_run(self):
        @built_workflow
        async def wf(x: int) -> int:
            return x

        assert isinstance(wf.as_agent(), SupportsAgentRun)


# ---------------------------------------------------------------------------
# Concurrent execution guard
# ---------------------------------------------------------------------------


class TestConcurrencyGuard:
    async def test_concurrent_run_raises(self):
        @built_workflow
        async def slow_wf(x: int) -> int:
            await asyncio.sleep(0.1)
            return x

        # Start first run
        stream = slow_wf.run(1, stream=True)

        # Try to start second run while first is active
        with pytest.raises(RuntimeError, match="already running"):
            slow_wf.run(2, stream=True)

        # Consume the stream to clean up
        await stream.get_final_response()

    async def test_run_after_completion(self):
        @built_workflow
        async def wf(x: int) -> int:
            return x

        result1 = await wf.run(1)
        assert result1.get_outputs() == [1]

        # Should be able to run again after first completes
        result2 = await wf.run(2)
        assert result2.get_outputs() == [2]


# ---------------------------------------------------------------------------
# Decorator forms
# ---------------------------------------------------------------------------


class TestDecoratorForms:
    def test_step_bare_decorator(self):
        @step
        async def my_step(x: int) -> int:
            return x

        assert isinstance(my_step, StepWrapper)
        assert my_step.name == "my_step"

    def test_step_with_name(self):
        @step(name="renamed")
        async def my_step(x: int) -> int:
            return x

        assert isinstance(my_step, StepWrapper)
        assert my_step.name == "renamed"

    def test_workflow_bare_decorator(self):
        @workflow
        async def my_wf(x: int) -> None:
            pass

        assert isinstance(my_wf, FunctionalWorkflowDefinition)
        assert my_wf.name == "my_wf"

    def test_workflow_with_params(self):
        @workflow(name="custom", description="desc")
        async def my_wf(x: int) -> None:
            pass

        assert isinstance(my_wf, FunctionalWorkflowDefinition)
        assert my_wf.name == "custom"
        assert my_wf.description == "desc"


# ---------------------------------------------------------------------------
# include_status_events
# ---------------------------------------------------------------------------


class TestIncludeStatusEvents:
    async def test_status_events_excluded_by_default(self):
        @built_workflow
        async def wf(x: int) -> int:
            return x

        result = await wf.run(1)
        status_in_list = [e for e in result if e.type == "status"]
        assert len(status_in_list) == 0

    async def test_status_events_included_when_requested(self):
        @built_workflow
        async def wf(x: int) -> int:
            return x

        result = await wf.run(1, include_status_events=True)
        status_in_list = [e for e in result if e.type == "status"]
        assert len(status_in_list) > 0


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    async def test_workflow_with_no_tasks(self):
        @built_workflow
        async def no_tasks(x: int) -> int:
            return x * 2

        result = await no_tasks.run(5)
        assert result.get_outputs() == [10]

    async def test_workflow_with_no_output(self):
        @built_workflow
        async def silent_wf(x: int) -> None:
            pass  # returns None — no output emitted

        result = await silent_wf.run(5)
        assert result.get_outputs() == []

    async def test_return_value_auto_yields_output(self):
        """Returning a non-None value automatically emits it as an output."""

        @built_workflow
        async def wf(x: int) -> int:
            return x * 3

        result = await wf.run(5)
        assert result.get_outputs() == [15]

    async def test_step_called_multiple_times(self):
        @built_workflow
        async def wf(x: int) -> int:
            a = await add_one(x)
            b = await add_one(a)
            return await add_one(b)

        result = await wf.run(0)
        assert result.get_outputs() == [3]  # 0+1+1+1

        # Should have 3 invoked and 3 completed events for add_one
        invoked = [e for e in result if e.type == "executor_invoked"]
        completed = [e for e in result if e.type == "executor_completed"]
        assert len(invoked) == 3
        assert len(completed) == 3


# ---------------------------------------------------------------------------
# Recovery after errors
# ---------------------------------------------------------------------------


class TestRecoveryAfterErrors:
    async def test_run_after_failure_is_allowed(self):
        @built_workflow
        async def wf(x: int) -> int:
            if x == 1:
                raise RuntimeError("boom")
            return x

        with pytest.raises(RuntimeError, match="boom"):
            await wf.run(1)

        # Must be able to run again after the failure
        result = await wf.run(2)
        assert result.get_outputs() == [2]

    async def test_step_sync_function_raises(self):
        with pytest.raises(TypeError, match="async functions"):

            @step  # type: ignore[arg-type, call-overload]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]  # pyright: ignore[reportArgumentType]
            def not_async(x: int) -> int:  # pyright: ignore[reportUnusedFunction]
                return x


# ---------------------------------------------------------------------------
# WorkflowInterrupted is BaseException
# ---------------------------------------------------------------------------


class TestWorkflowInterruptedIsBaseException:
    async def test_except_exception_does_not_catch_interrupt(self):
        """User code with ``except Exception`` should not catch WorkflowInterrupted."""
        caught = False

        @built_workflow
        async def wf(x: int, ctx: RunContext) -> str:
            nonlocal caught
            try:
                return await ctx.request_info("need review", response_type=str, request_id="r1")
            except Exception:
                # This should NOT catch WorkflowInterrupted
                caught = True
                return "caught!"

        result = await wf.run("data")
        # Should have a pending request, NOT "caught!"
        assert result.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert result.get_outputs() == []
        assert caught is False


# ---------------------------------------------------------------------------
# Checkpoint validation
# ---------------------------------------------------------------------------


class TestCheckpointValidation:
    def test_wrapper_identity_includes_code_constants(self):
        async def plus_one(value: int) -> int:
            return value + 1

        async def plus_two(value: int) -> int:
            return value + 2

        first = FunctionType(plus_one.__code__.replace(co_firstlineno=1), globals(), "generated")
        second = FunctionType(plus_two.__code__.replace(co_firstlineno=1), globals(), "generated")
        first.__module__ = second.__module__ = "test_module"
        first.__qualname__ = second.__qualname__ = "generated"

        first_identity, first_is_durable = _get_step_wrapper_identity(first)
        second_identity, second_is_durable = _get_step_wrapper_identity(second)

        assert first_is_durable is True
        assert second_is_durable is True
        assert first_identity != second_identity

    def test_wrapper_identity_includes_defaults_and_closure_state(self):
        async def template(value: int = 0) -> int:
            return value

        first_default = FunctionType(template.__code__, globals(), "generated", (1,))
        second_default = FunctionType(template.__code__, globals(), "generated", (2,))
        first_default.__module__ = second_default.__module__ = "test_module"
        first_default.__qualname__ = second_default.__qualname__ = "generated"

        def make(label: str) -> Callable[[int], Awaitable[str]]:
            async def generated(value: int) -> str:
                return f"{label}:{value}"

            return generated

        first_closure = make("first")
        second_closure = make("second")

        assert _get_step_wrapper_identity(first_default)[0] != _get_step_wrapper_identity(second_default)[0]
        first_closure_identity, first_closure_is_durable = _get_step_wrapper_identity(first_closure)
        second_closure_identity, second_closure_is_durable = _get_step_wrapper_identity(second_closure)
        assert first_closure_is_durable is False
        assert second_closure_is_durable is False
        assert first_closure_identity != second_closure_identity

    def test_wrapper_identity_marks_mutable_closure_state_non_durable(self):
        state = ["A"]

        async def generated(value: str) -> str:
            return f"{state[0]}:{value}"

        _, is_durable = _get_step_wrapper_identity(generated)

        assert is_durable is False

    def test_attribute_name_does_not_discover_same_named_global_helper(self):
        @step
        async def unrelated_step(value: str) -> str:
            return value

        async def unrelated_helper(value: str) -> str:
            return await unrelated_step(value)

        class Client:
            async def signature_probe(self, value: str) -> str:
                return value

        client = Client()
        globals()["signature_probe"] = unrelated_helper
        try:

            @built_workflow
            async def wf(value: str) -> str:
                return await client.signature_probe(value)

            wrappers, _ = wf._discover_workflow_dependencies(wf._func)  # pyright: ignore[reportPrivateUsage]
        finally:
            del globals()["signature_probe"]

        assert unrelated_step not in wrappers

    async def test_checkpoint_signature_mismatch_raises(self):
        from agent_framework import WorkflowCheckpoint

        storage = InMemoryCheckpointStorage()

        @built_workflow(name="my_wf", checkpoint_storage=storage)
        async def wf(x: int) -> int:
            return x

        # Manually create a checkpoint with a different signature hash
        bad_checkpoint = WorkflowCheckpoint(
            workflow_name="my_wf",
            graph_signature_hash="totally_different_hash",
            state={"_step_cache": {}, "_original_message": 1},
        )
        ckpt_id = await storage.save(bad_checkpoint)

        # Should fail due to hash mismatch
        with pytest.raises(ValueError, match="not compatible"):
            await wf.run(checkpoint_id=ckpt_id)

    async def test_import_step_cache_malformed_key(self):
        ctx = _RunContext("test")
        with pytest.raises(ValueError, match="Corrupted step cache"):
            ctx._import_step_cache({"invalid_key_no_separator": 42})  # pyright: ignore[reportPrivateUsage]

    async def test_import_step_cache_non_integer_index(self):
        ctx = _RunContext("test")
        with pytest.raises(ValueError, match="Corrupted step cache"):
            ctx._import_step_cache({"step_name::abc": 42})  # pyright: ignore[reportPrivateUsage]

    async def test_step_cache_round_trips_versioned_and_legacy_keys(self):
        ctx = _RunContext("test")
        automatic_key = ctx._get_automatic_step_cache_key(  # pyright: ignore[reportPrivateUsage]
            "automatic",
            "a" * 64,
            "b" * 64,
        )
        explicit_key = ctx._get_explicit_step_cache_key(  # pyright: ignore[reportPrivateUsage]
            "explicit",
            "c" * 64,
            "b" * 64,
        )
        ctx._step_cache = {automatic_key: "auto", explicit_key: "explicit", "legacy::0": "legacy"}
        ctx._step_cache_auto_request_info_counts = {automatic_key: 1, explicit_key: 2, "legacy::0": 3}

        restored = _RunContext("test")
        restored._import_step_cache(ctx._export_step_cache())  # pyright: ignore[reportPrivateUsage]
        restored._import_step_cache_auto_request_info_counts(  # pyright: ignore[reportPrivateUsage]
            ctx._export_step_cache_auto_request_info_counts()
        )

        assert restored._step_cache == ctx._step_cache
        assert restored._step_cache_auto_request_info_counts == ctx._step_cache_auto_request_info_counts

    async def test_import_step_cache_rejects_malformed_versioned_key(self):
        ctx = _RunContext("test")
        with pytest.raises(ValueError, match="Corrupted step cache"):
            ctx._import_step_cache(  # pyright: ignore[reportPrivateUsage]
                {'v2::["auto","step","identity",-1]': 42}
            )


# ---------------------------------------------------------------------------
# executor_bypassed event on replay (review comment #3)
# ---------------------------------------------------------------------------


class TestExecutorBypassed:
    async def test_cached_step_emits_bypassed_event(self):
        """When a step replays from cache, it should emit executor_bypassed."""
        storage = InMemoryCheckpointStorage()
        call_count = 0

        @step(replay_key=lambda x: str(x))
        async def tracked(x: int) -> int:
            nonlocal call_count
            call_count += 1
            return x + 1

        @built_workflow(checkpoint_storage=storage)
        async def wf(x: int) -> int:
            return await tracked(x)

        # First run — live execution
        result1 = await wf.run(5)
        assert result1.get_outputs() == [6]
        assert call_count == 1

        event_types1 = [e.type for e in result1]
        assert "executor_invoked" in event_types1
        assert "executor_completed" in event_types1
        assert "executor_bypassed" not in event_types1

        # Restore from checkpoint — cached replay
        ckpt_id = (await storage.list_checkpoints(workflow_name="wf"))[-1].checkpoint_id
        result2 = await wf.run(checkpoint_id=ckpt_id)
        assert result2.get_outputs() == [6]
        assert call_count == 1  # not called again

        event_types2 = [e.type for e in result2]
        assert "executor_bypassed" in event_types2
        # Should NOT have the live-execution pair
        assert "executor_invoked" not in event_types2
        assert "executor_completed" not in event_types2

    async def test_bypassed_event_carries_cached_data(self):
        storage = InMemoryCheckpointStorage()

        @step
        async def compute(x: int) -> int:
            return x * 10

        @built_workflow(checkpoint_storage=storage)
        async def wf(x: int) -> int:
            return await compute(x)

        await wf.run(3)
        ckpt_id = (await storage.list_checkpoints(workflow_name="wf"))[-1].checkpoint_id

        result = await wf.run(checkpoint_id=ckpt_id)
        bypassed = [e for e in result if e.type == "executor_bypassed"]
        assert len(bypassed) == 1
        assert bypassed[0].executor_id == "compute"
        assert bypassed[0].data == 30


# ---------------------------------------------------------------------------
# request_info inside @step (review comment #1)
# ---------------------------------------------------------------------------


class TestRequestInfoInStep:
    async def test_step_with_run_context_injection(self):
        """A @step function with a RunContext parameter gets it auto-injected."""

        @step
        async def review_step(doc: str, ctx: RunContext) -> str:
            feedback = await ctx.request_info({"draft": doc}, response_type=str, request_id="s1")
            return f"reviewed: {feedback}"

        @built_workflow
        async def wf(doc: str) -> str:
            return await review_step(doc)

        # Phase 1: should interrupt
        result1 = await wf.run("my doc")
        assert result1.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert len(result1.get_request_info_events()) == 1
        assert result1.get_request_info_events()[0].request_id == "s1"

        # Phase 2: resume
        result2 = await wf.run(responses={"s1": "LGTM"})
        assert result2.get_outputs() == ["reviewed: LGTM"]

    async def test_step_works_outside_workflow_with_explicit_ctx(self):
        """Outside a workflow, the step is transparent — caller provides ctx."""

        @step
        async def needs_ctx(data: str, ctx: RunContext) -> str:
            val = ctx.get_state("key", "default")
            return f"{data}:{val}"

        # Outside a workflow, pass through directly — caller supplies ctx
        ctx = RunContext("test")
        ctx.set_state("key", "hello")
        result = await needs_ctx("data", ctx)
        assert result == "data:hello"

    async def test_step_injects_ctx_before_user_positional_parameters(self):
        """RunContext injection should not conflict when ctx is the first step parameter."""

        @step
        async def needs_ctx_first(ctx: RunContext, data: str) -> str:
            ctx.set_state("seen", data)
            return f"{data}:{ctx.get_state('seen')}"

        @built_workflow
        async def wf(data: str) -> str:
            return await needs_ctx_first(data)

        result = await wf.run("draft")

        assert result.get_outputs() == ["draft:draft"]

    async def test_get_run_context_inside_workflow(self):
        """get_run_context() returns the active RunContext inside a workflow."""
        from agent_framework import get_run_context

        captured_ctx = None

        @step
        async def capture_ctx(x: int) -> int:
            nonlocal captured_ctx
            captured_ctx = get_run_context()  # type: ignore[assignment]
            return x

        @built_workflow
        async def wf(x: int) -> int:
            return await capture_ctx(x)

        await wf.run(1)
        assert captured_ctx is not None
        assert isinstance(captured_ctx, RunContext)

    async def test_get_run_context_outside_workflow(self):
        """get_run_context() returns None outside a workflow."""
        from agent_framework import get_run_context

        assert get_run_context() is None


# ---------------------------------------------------------------------------
# None response handling (review comment #2)
# ---------------------------------------------------------------------------


class TestNoneResponseHandling:
    async def test_none_response_logs_warning(self):
        """Providing None as a response value should log a warning."""

        @built_workflow
        async def wf(doc: str, ctx: RunContext) -> str:
            val = await ctx.request_info("need input", response_type=str, request_id="r1")
            return f"got: {val}"

        # Phase 1
        await wf.run("start")

        # Phase 2: resume with None response — should warn but still work
        with caplog_context(logging.getLogger("agent_framework._workflows._functional")) as logs:
            result = await wf.run(responses={"r1": None})

        assert result.get_outputs() == ["got: None"]
        assert any("None" in msg and "r1" in msg for msg in logs)

    async def test_none_response_is_returned(self):
        """None is a valid (if discouraged) response value."""

        @built_workflow
        async def wf(x: int, ctx: RunContext) -> str:
            val = await ctx.request_info("need data", response_type=str, request_id="r1")
            return f"value={val}"

        await wf.run(1)
        result = await wf.run(responses={"r1": None})
        assert result.get_outputs() == ["value=None"]


# Helper for capturing log messages


@contextmanager
def caplog_context(target_logger: logging.Logger) -> Generator[list[str]]:
    """Capture log messages from a specific logger."""
    messages: list[str] = []

    class _Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(self.format(record))

    handler = _Handler()
    handler.setLevel(logging.WARNING)
    target_logger.addHandler(handler)
    try:
        yield messages
    finally:
        target_logger.removeHandler(handler)


# ---------------------------------------------------------------------------
# Combined regression tests (cross-cutting review comments #1, #2, #3)
# ---------------------------------------------------------------------------


class TestHITLInStepWithCaching:
    """Regression tests: request_info inside @step combined with caching and bypass."""

    async def test_in_flight_gather_sibling_is_cached_before_pause_snapshot(self):
        storage = InMemoryCheckpointStorage()
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        release_sibling = asyncio.Event()
        sibling_calls = 0

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("y?", int, request_id="y")

        @step(replay_key=lambda: "model")
        async def model() -> str:
            nonlocal sibling_calls
            sibling_calls += 1
            sibling_started.set()
            await release_sibling.wait()
            return f"answer #{sibling_calls}"

        @built_workflow(checkpoint_storage=storage)
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), model()))

        initial_task = asyncio.ensure_future(wf.run(1))
        try:
            await interrupting.wait()
            await asyncio.sleep(0)
            assert not initial_task.done()
        finally:
            release_sibling.set()

        paused = await initial_task
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        pause_checkpoint = checkpoints[-1]
        resumed = await wf.run(responses={"y": 5})

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert "answer #1" in pause_checkpoint.state["_step_cache"].values()
        assert resumed.get_outputs() == [[5, "answer #1"]]
        assert sibling_calls == 1

    async def test_cancelling_pause_settlement_cancels_tracked_sibling(self):
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        sibling_finished = asyncio.Event()
        sibling_task: asyncio.Task[Any] | None = None

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("y?", int, request_id="y")

        @step(replay_key=lambda: "model")
        async def model() -> str:
            nonlocal sibling_task
            sibling_task = asyncio.current_task()
            sibling_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                sibling_finished.set()
            return "unreachable"

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), model()))

        run_task = asyncio.ensure_future(wf.run(1))
        try:
            await asyncio.wait_for(interrupting.wait(), timeout=5)
            await asyncio.sleep(0)
            run_task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(run_task, timeout=5)

            await asyncio.wait_for(sibling_finished.wait(), timeout=5)
            assert sibling_task is not None
            assert sibling_task.cancelled()
        finally:
            if sibling_task is not None and not sibling_task.done():
                sibling_task.cancel()
                await asyncio.gather(sibling_task, return_exceptions=True)

    async def test_unawaited_background_task_is_cancelled_before_pause_returns(self):
        background_started = asyncio.Event()
        background_finished = asyncio.Event()
        background_task: asyncio.Task[None] | None = None

        async def background() -> None:
            background_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                background_finished.set()

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> int:
            nonlocal background_task
            background_task = asyncio.create_task(background())
            await background_started.wait()
            return await ctx.request_info("y?", int, request_id="y")

        try:
            paused = await asyncio.wait_for(wf.run(1), timeout=1)

            assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
            assert background_task is not None
            assert background_task.cancelled()
            assert background_finished.is_set()
        finally:
            if background_task is not None and not background_task.done():
                background_task.cancel()
                await asyncio.gather(background_task, return_exceptions=True)

    async def test_detached_step_does_not_run_after_sibling_interrupts(self):
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        release = asyncio.Event()
        late_finished = asyncio.Event()
        late_calls = 0

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("y?", int, request_id="y")

        @step(replay_key=lambda: "sibling")
        async def sibling() -> str:
            sibling_started.set()
            await release.wait()
            return "done"

        @step(replay_key=lambda: "late")
        async def late() -> str:
            nonlocal late_calls
            late_calls += 1
            late_finished.set()
            return f"late #{late_calls}"

        async def detached() -> None:
            await release.wait()
            await late()

        @built_workflow
        async def wf(_: int) -> list[object]:
            asyncio.create_task(detached())
            return list(await asyncio.gather(ask(), sibling()))

        run_task = asyncio.ensure_future(wf.run(1))
        await interrupting.wait()
        await asyncio.sleep(0)
        release.set()
        paused = await asyncio.wait_for(run_task, timeout=5)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert late_calls == 0

        resumed = await asyncio.wait_for(wf.run(responses={"y": 5}), timeout=5)
        await asyncio.wait_for(late_finished.wait(), timeout=5)

        assert resumed.get_outputs() == [[5, "done"]]
        assert late_calls == 1

    async def test_detached_task_cannot_mutate_state_after_swallowed_interruption(self):
        background_started = asyncio.Event()
        release_background = asyncio.Event()

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> str:
            async def background() -> None:
                background_started.set()
                await release_background.wait()
                ctx.set_state("leaked", "yes")

            asyncio.create_task(background())
            await background_started.wait()
            with suppress(asyncio.CancelledError):
                await ctx.request_info("continue?", int, request_id="r")
            release_background.set()
            await asyncio.sleep(0)
            return "ignored"

        paused = await wf.run(1)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert wf._last_state == {}  # pyright: ignore[reportPrivateUsage]

    async def test_preheld_mutable_state_cannot_change_after_pause(self):
        background_started = asyncio.Event()
        release_background = asyncio.Event()

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> list[str]:
            if not ctx.get_state("background_initialized", False):
                ctx.set_state("background_initialized", True)
                ctx.set_state("items", [])
                items = ctx.get_state("items")

                async def background() -> None:
                    background_started.set()
                    await release_background.wait()
                    items.append("leaked")

                asyncio.create_task(background())
                await background_started.wait()

            with suppress(asyncio.CancelledError):
                await ctx.request_info("continue?", int, request_id="r")
            release_background.set()
            await asyncio.sleep(0)
            return ctx.get_state("items")

        paused = await wf.run(1)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert wf._last_state == {  # pyright: ignore[reportPrivateUsage]
            "background_initialized": True,
            "items": [],
        }

        resumed = await wf.run(responses={"r": 1})
        assert resumed.get_outputs() == [[]]

    async def test_non_deepcopyable_state_pauses_without_checkpoint_storage(self):
        import threading

        lock = threading.Lock()

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> str:
            if ctx.get_state("lock") is None:
                ctx.set_state("lock", lock)
            answer = await ctx.request_info("continue?", int, request_id="r")
            return f"{answer}:{ctx.get_state('lock') is lock}"

        paused = await wf.run(1)
        resumed = await wf.run(responses={"r": 5})

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert resumed.get_outputs() == ["5:True"]

    async def test_nested_mutable_state_isolated_with_non_deepcopyable_leaf(self):
        import threading

        background_started = asyncio.Event()
        release_background = asyncio.Event()
        lock = threading.Lock()

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> tuple[list[str], bool]:
            if ctx.get_state("bundle") is None:
                items: list[str] = []
                bundle = {"items": items, "lock": lock}
                ctx.set_state("bundle", bundle)

                async def background() -> None:
                    background_started.set()
                    await release_background.wait()
                    items.append("leaked")

                asyncio.create_task(background())
                await background_started.wait()

            with suppress(asyncio.CancelledError):
                await ctx.request_info("continue?", int, request_id="r")
            release_background.set()
            await asyncio.sleep(0)
            restored = ctx.get_state("bundle")
            return restored["items"], restored["lock"] is lock

        paused = await wf.run(1)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert wf._last_state["bundle"]["items"] == []  # pyright: ignore[reportPrivateUsage]
        assert wf._last_state["bundle"]["lock"] is lock  # pyright: ignore[reportPrivateUsage]

        resumed = await wf.run(responses={"r": 1})
        assert resumed.get_outputs() == [([], True)]

    async def test_mutable_dict_key_isolated_with_non_deepcopyable_value(self):
        import threading

        class MutableKey:
            def __init__(self) -> None:
                self.items: list[str] = []

        background_started = asyncio.Event()
        release_background = asyncio.Event()
        key = MutableKey()
        lock = threading.Lock()

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> tuple[list[str], bool]:
            if ctx.get_state("bundle") is None:
                ctx.set_state("bundle", {key: "value", "lock": lock})

                async def background() -> None:
                    background_started.set()
                    await release_background.wait()
                    key.items.append("leaked")

                asyncio.create_task(background())
                await background_started.wait()

            with suppress(asyncio.CancelledError):
                await ctx.request_info("continue?", int, request_id="r")
            release_background.set()
            await asyncio.sleep(0)
            restored = ctx.get_state("bundle")
            restored_key = next(item for item in restored if isinstance(item, MutableKey))
            return restored_key.items, restored["lock"] is lock

        paused = await wf.run(1)
        restored_key = next(
            item
            for item in wf._last_state["bundle"]  # pyright: ignore[reportPrivateUsage]
            if isinstance(item, MutableKey)
        )

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert restored_key is not key
        assert restored_key.items == []

        resumed = await wf.run(responses={"r": 1})
        assert resumed.get_outputs() == [([], True)]

    async def test_repeated_key_with_unhashable_copy_preserves_original(self):
        class HashableBadCopy:
            def __deepcopy__(self, memo: dict[int, Any]) -> list[Any]:
                return []

        key = HashableBadCopy()

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> bool:
            if ctx.get_state("bundle") is None:
                ctx.set_state("bundle", {"items": [key], "mapping": {key: "value"}})
            answer = await ctx.request_info("continue?", int, request_id="r")
            assert answer == 1
            restored = ctx.get_state("bundle")
            restored_key = next(iter(restored["mapping"]))
            return restored["items"][0] is restored_key is key

        paused = await wf.run(1)
        resumed = await wf.run(responses={"r": 1})

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert resumed.get_outputs() == [True]

    async def test_tuple_alias_uses_finalized_hashable_key_snapshot(self):
        class HashableBadCopy:
            def __deepcopy__(self, memo: dict[int, Any]) -> list[Any]:
                return []

        key = HashableBadCopy()

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> bool:
            if ctx.get_state("bundle") is None:
                ctx.set_state("bundle", {"items": [(key,)], "mapping": {key: "value"}})
            answer = await ctx.request_info("continue?", int, request_id="r")
            assert answer == 1
            restored = ctx.get_state("bundle")
            restored_key = next(iter(restored["mapping"]))
            return restored["items"][0][0] is restored_key is key

        paused = await wf.run(1)
        resumed = await wf.run(responses={"r": 1})

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert resumed.get_outputs() == [True]

    async def test_tuple_alias_revisited_when_later_used_as_state_dict_key(self):
        class HashableBadCopy:
            def __deepcopy__(self, memo: dict[int, Any]) -> list[Any]:
                return []

        key = HashableBadCopy()
        tuple_key = (key,)

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> bool:
            if ctx.get_state("items") is None:
                ctx.set_state("items", [tuple_key])
                ctx.set_state("mapping", {tuple_key: "value"})
            answer = await ctx.request_info("continue?", int, request_id="r")
            assert answer == 1
            restored_items = ctx.get_state("items")
            restored_key = next(iter(ctx.get_state("mapping")))
            return restored_items[0] is restored_key and restored_key[0] is key

        paused = await wf.run(1)
        resumed = await wf.run(responses={"r": 1})

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert resumed.get_outputs() == [True]

    async def test_mutable_container_subclass_isolated_with_non_deepcopyable_leaf(self):
        import threading

        class Bundle(dict[str, Any]):
            lock: Any

        background_started = asyncio.Event()
        release_background = asyncio.Event()
        lock = threading.Lock()

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> tuple[list[str], bool]:
            if ctx.get_state("bundle") is None:
                items: list[str] = []
                bundle = Bundle(items=items)
                bundle.lock = lock
                ctx.set_state("bundle", bundle)

                async def background() -> None:
                    background_started.set()
                    await release_background.wait()
                    items.append("leaked")

                asyncio.create_task(background())
                await background_started.wait()

            with suppress(asyncio.CancelledError):
                await ctx.request_info("continue?", int, request_id="r")
            release_background.set()
            await asyncio.sleep(0)
            restored = ctx.get_state("bundle")
            return restored["items"], restored.lock is lock

        paused = await wf.run(1)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert wf._last_state["bundle"]["items"] == []  # pyright: ignore[reportPrivateUsage]

        resumed = await wf.run(responses={"r": 1})
        assert resumed.get_outputs() == [([], True)]

    async def test_custom_object_state_isolated_with_non_deepcopyable_leaf(self):
        import threading

        @dataclass
        class Bundle:
            items: list[str]
            lock: Any

        background_started = asyncio.Event()
        release_background = asyncio.Event()
        lock = threading.Lock()

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> tuple[list[str], bool]:
            if ctx.get_state("bundle") is None:
                items: list[str] = []
                bundle = Bundle(items=items, lock=lock)
                ctx.set_state("bundle", bundle)

                async def background() -> None:
                    background_started.set()
                    await release_background.wait()
                    items.append("leaked")

                asyncio.create_task(background())
                await background_started.wait()

            with suppress(asyncio.CancelledError):
                await ctx.request_info("continue?", int, request_id="r")
            release_background.set()
            await asyncio.sleep(0)
            restored = ctx.get_state("bundle")
            return restored.items, restored.lock is lock

        paused = await wf.run(1)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert wf._last_state["bundle"].items == []  # pyright: ignore[reportPrivateUsage]

        resumed = await wf.run(responses={"r": 1})
        assert resumed.get_outputs() == [([], True)]

    async def test_tuple_cycle_preserved_with_non_deepcopyable_leaf(self):
        import threading

        lock = threading.Lock()

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> tuple[bool, bool]:
            if ctx.get_state("cycle") is None:
                cyclic_list: list[Any] = []
                cyclic_tuple = (cyclic_list, lock)
                cyclic_list.append(cyclic_tuple)
                ctx.set_state("cycle", cyclic_tuple)
            answer = await ctx.request_info("continue?", int, request_id="r")
            assert answer == 1
            restored = ctx.get_state("cycle")
            return restored is restored[0][0], restored[1] is lock

        paused = await wf.run(1)
        restored = wf._last_state["cycle"]  # pyright: ignore[reportPrivateUsage]

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert restored is restored[0][0]
        assert restored[1] is lock

        resumed = await wf.run(responses={"r": 1})
        assert resumed.get_outputs() == [(True, True)]

    async def test_pause_owned_task_cannot_mutate_state_after_step_finishes(self):
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        release_sibling = asyncio.Event()

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("continue?", int, request_id="r")

        @step(replay_key=lambda: "sibling")
        async def sibling() -> str:
            sibling_started.set()
            await release_sibling.wait()
            return "done"

        async def sibling_branch(ctx: RunContext) -> str:
            result = await sibling()
            ctx.set_state("leaked", "yes")
            return result

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> list[object]:
            return list(await asyncio.gather(ask(), sibling_branch(ctx)))

        run_task = asyncio.ensure_future(wf.run(1))
        await interrupting.wait()
        release_sibling.set()
        paused = await run_task

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert wf._last_state == {}  # pyright: ignore[reportPrivateUsage]

    async def test_pause_owned_task_cannot_start_step_after_step_finishes(self):
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        release_sibling = asyncio.Event()
        tail_finished = asyncio.Event()
        tail_calls = 0

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("continue?", int, request_id="r")

        @step(replay_key=lambda: "sibling")
        async def sibling() -> str:
            sibling_started.set()
            await release_sibling.wait()
            return "done"

        @step(replay_key=lambda: "tail")
        async def tail() -> str:
            nonlocal tail_calls
            tail_calls += 1
            tail_finished.set()
            return f"tail #{tail_calls}"

        async def sibling_branch() -> list[str]:
            return [await sibling(), await tail()]

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), sibling_branch()))

        run_task = asyncio.ensure_future(wf.run(1))
        await interrupting.wait()
        release_sibling.set()
        paused = await run_task

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert tail_calls == 0

        resumed = await wf.run(responses={"r": 1})
        await tail_finished.wait()

        assert resumed.get_outputs() == [[1, ["done", "tail #1"]]]
        assert tail_calls == 1

    async def test_existing_pause_owned_branch_cannot_enter_first_step(self):
        branch_ready = asyncio.Event()
        release_branch = asyncio.Event()
        tail_finished = asyncio.Event()
        tail_calls = 0

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await branch_ready.wait()
            return await ctx.request_info("continue?", int, request_id="r")

        @step(replay_key=lambda: "tail")
        async def tail() -> str:
            nonlocal tail_calls
            tail_calls += 1
            tail_finished.set()
            return f"tail #{tail_calls}"

        async def branch() -> str:
            branch_ready.set()
            await release_branch.wait()
            return await tail()

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), branch()))

        run_task = asyncio.ensure_future(wf.run(1))
        await branch_ready.wait()
        await asyncio.sleep(0)
        release_branch.set()
        paused = await asyncio.wait_for(run_task, timeout=5)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert tail_calls == 0

        resumed = await wf.run(responses={"r": 1})
        await tail_finished.wait()

        assert resumed.get_outputs() == [[1, "tail #1"]]
        assert tail_calls == 1

    async def test_handled_task_failure_does_not_replace_pause(self):
        async def fail() -> None:
            raise ValueError("handled")

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> int:
            outcome = (await asyncio.gather(fail(), return_exceptions=True))[0]
            assert isinstance(outcome, ValueError)
            return await ctx.request_info("y?", int, request_id="y")

        paused = await wf.run(1)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS

    async def test_concurrent_handled_step_failure_does_not_replace_pause(self):
        ask_started = asyncio.Event()
        fail_started = asyncio.Event()
        release = asyncio.Event()

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            ask_started.set()
            await fail_started.wait()
            await release.wait()
            return await ctx.request_info("y?", int, request_id="y")

        @step(replay_key=lambda: "fail")
        async def fail() -> None:
            fail_started.set()
            await ask_started.wait()
            await release.wait()
            raise RuntimeError("handled")

        @built_workflow
        async def wf(_: int) -> list[object]:
            tasks = asyncio.gather(ask(), fail(), return_exceptions=True)
            await ask_started.wait()
            await fail_started.wait()
            release.set()
            return list(await tasks)

        paused = await wf.run(1)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert paused.get_outputs() == []

    async def test_swallowed_pause_still_surfaces_unhandled_sibling_failure(self):
        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            return await ctx.request_info("y?", int, request_id="y")

        async def fail() -> None:
            await asyncio.sleep(0)
            raise RuntimeError("boom")

        @built_workflow
        async def wf(_: int) -> list[object]:
            try:
                return list(await asyncio.gather(ask(), fail()))
            except asyncio.CancelledError:
                return ["ignored"]

        with pytest.raises(RuntimeError, match="boom"):
            await wf.run(1)

    async def test_nested_unhandled_sibling_failure_replaces_pause(self):
        async def child_ask(ctx: RunContext) -> int:
            return await ctx.request_info("y?", int, request_id="y")

        async def child_fail() -> None:
            await asyncio.sleep(0)
            raise RuntimeError("boom")

        @step(replay_key=lambda: "outer")
        async def outer() -> list[object]:
            ctx = get_run_context()
            assert ctx is not None
            return list(await asyncio.gather(child_ask(ctx), child_fail()))

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(outer()))

        with pytest.raises(RuntimeError, match="boom"):
            await wf.run(1)

    async def test_wait_for_wrapped_sibling_failure_replaces_pause(self):
        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            return await ctx.request_info("y?", int, request_id="y")

        async def fail() -> None:
            await asyncio.sleep(0)
            raise RuntimeError("boom")

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.wait_for(asyncio.gather(ask(), fail()), timeout=10))

        with pytest.raises(RuntimeError, match="boom"):
            await wf.run(1)

    @pytest.mark.parametrize("wrapper", ["wait_for", "shield"])
    async def test_wrapped_request_info_pauses_and_resumes(self, wrapper: str):
        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            return await ctx.request_info("y?", int, request_id="y")

        @built_workflow
        async def wf(_: int) -> int:
            if wrapper == "wait_for":
                return await asyncio.wait_for(ask(), timeout=10)
            return await asyncio.shield(ask())

        paused = await wf.run(1)
        resumed = await wf.run(responses={"y": 5})

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert resumed.get_outputs() == [5]

    async def test_gather_shield_wrapped_request_info_pauses_and_resumes(self):
        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            return await ctx.request_info("y?", int, request_id="y")

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(asyncio.shield(ask())))

        paused = await wf.run(1)
        resumed = await wf.run(responses={"y": 5})

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert resumed.get_outputs() == [[5]]

    async def test_user_cancellation_after_swallowed_pause_is_not_reclassified(self):
        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            return await ctx.request_info("y?", int, request_id="y")

        @built_workflow
        async def wf(_: int) -> None:
            await asyncio.gather(ask(), return_exceptions=True)
            raise asyncio.CancelledError("user cancel")

        with pytest.raises(asyncio.CancelledError):
            await wf.run(1)

    @pytest.mark.parametrize("mode", ["raise", "cancel"])
    async def test_empty_root_cancellation_after_swallowed_pause_is_not_reclassified(self, mode: str):
        @built_workflow
        async def wf(_: int, ctx: RunContext) -> None:
            with suppress(asyncio.CancelledError):
                await ctx.request_info("y?", int, request_id="y")
            if mode == "cancel":
                task = asyncio.current_task()
                assert task is not None
                task.cancel()
                await asyncio.sleep(0)
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await wf.run(1)

    async def test_helper_empty_cancellation_after_swallowed_pause_is_not_reclassified(self):
        @built_workflow
        async def wf(_: int, ctx: RunContext) -> None:
            async def helper() -> None:
                with suppress(asyncio.CancelledError):
                    await ctx.request_info("y?", int, request_id="y")
                raise asyncio.CancelledError

            await helper()

        with pytest.raises(asyncio.CancelledError):
            await wf.run(1)

    async def test_concurrent_unhandled_step_failure_replaces_pause(self):
        ask_started = asyncio.Event()
        fail_started = asyncio.Event()
        release = asyncio.Event()

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            ask_started.set()
            await fail_started.wait()
            await release.wait()
            return await ctx.request_info("y?", int, request_id="y")

        @step(replay_key=lambda: "fail")
        async def fail() -> None:
            fail_started.set()
            await ask_started.wait()
            await release.wait()
            await asyncio.sleep(0)
            raise RuntimeError("boom")

        @built_workflow
        async def wf(_: int) -> list[object]:
            tasks = asyncio.gather(ask(), fail())
            await ask_started.wait()
            await fail_started.wait()
            release.set()
            return list(await tasks)

        with pytest.raises(RuntimeError, match="boom"):
            await wf.run(1)

    async def test_concurrent_unhandled_plain_failure_replaces_pause(self):
        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            return await ctx.request_info("y?", int, request_id="y")

        async def fail() -> None:
            await asyncio.sleep(0)
            raise RuntimeError("boom")

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), fail()))

        with pytest.raises(RuntimeError, match="boom"):
            await wf.run(1)

    async def test_concurrent_user_cancellation_replaces_pause(self):
        cancel_started = asyncio.Event()
        interrupting = asyncio.Event()

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await cancel_started.wait()
            interrupting.set()
            return await ctx.request_info("y?", int, request_id="y")

        @step(replay_key=lambda: "cancel")
        async def cancel() -> None:
            cancel_started.set()
            await interrupting.wait()
            await asyncio.sleep(0)
            raise asyncio.CancelledError("user cancel")

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), cancel()))

        with pytest.raises(asyncio.CancelledError):
            await wf.run(1)

    async def test_explicit_sibling_task_cancel_replaces_pause(self):
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        sibling_task: asyncio.Task[str] | None = None

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("y?", int, request_id="y")

        @step(replay_key=lambda: "sibling")
        async def sibling() -> str:
            nonlocal sibling_task
            sibling_task = asyncio.current_task()
            sibling_started.set()
            await asyncio.Event().wait()
            return "unreachable"

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), sibling()))

        run_task = asyncio.ensure_future(wf.run(1))
        await interrupting.wait()
        assert sibling_task is not None
        sibling_task.cancel("user cancel")

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run_task, timeout=5)

    async def test_preexisting_child_cancel_is_not_claimed_by_cleanup(self):
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        release_sibling = asyncio.Event()
        background_started = asyncio.Event()

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("y?", int, request_id="y")

        async def background() -> None:
            background_started.set()
            await asyncio.Event().wait()

        @step(replay_key=lambda: "sibling")
        async def sibling() -> str:
            sibling_started.set()
            await release_sibling.wait()
            background_task = asyncio.create_task(background())
            await background_started.wait()
            background_task.cancel("user cancel")
            return "done"

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), sibling()))

        run_task = asyncio.ensure_future(wf.run(1))
        await interrupting.wait()
        release_sibling.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run_task, timeout=5)

    async def test_swallowed_child_cancel_can_be_cancelled_by_cleanup(self):
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        release_sibling = asyncio.Event()
        background_started = asyncio.Event()
        background_finished = asyncio.Event()

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("y?", int, request_id="y")

        async def background() -> None:
            background_started.set()
            with suppress(asyncio.CancelledError):
                await asyncio.Event().wait()
            try:
                await asyncio.Event().wait()
            finally:
                background_finished.set()

        @step(replay_key=lambda: "sibling")
        async def sibling() -> str:
            sibling_started.set()
            await release_sibling.wait()
            background_task = asyncio.create_task(background())
            await background_started.wait()
            background_task.cancel("user cancel")
            return "done"

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), sibling()))

        run_task = asyncio.ensure_future(wf.run(1))
        await interrupting.wait()
        release_sibling.set()
        paused = await asyncio.wait_for(run_task, timeout=5)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert background_finished.is_set()

    async def test_later_task_cancel_after_swallowed_pause_is_not_suppressed(self):
        second_started = asyncio.Event()
        first_swallowed = asyncio.Event()
        second_interrupting = asyncio.Event()
        first_task: asyncio.Task[str] | None = None

        @step(replay_key=lambda: "first")
        async def first(ctx: RunContext) -> str:
            nonlocal first_task
            first_task = asyncio.current_task()
            await second_started.wait()
            with suppress(asyncio.CancelledError):
                await ctx.request_info("first?", int, request_id="r1")
            first_swallowed.set()
            await asyncio.Event().wait()
            return "unreachable"

        @step(replay_key=lambda: "second")
        async def second(ctx: RunContext) -> int:
            second_started.set()
            await first_swallowed.wait()
            second_interrupting.set()
            return await ctx.request_info("second?", int, request_id="r2")

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(first(), second()))

        run_task = asyncio.ensure_future(wf.run(1))
        await second_interrupting.wait()
        assert first_task is not None
        first_task.cancel("user cancel")

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run_task, timeout=5)

    async def test_later_empty_cancellation_after_swallowed_pause_is_not_suppressed(self):
        second_started = asyncio.Event()
        first_swallowed = asyncio.Event()
        second_interrupting = asyncio.Event()
        release_first = asyncio.Event()

        @step(replay_key=lambda: "first")
        async def first(ctx: RunContext) -> str:
            await second_started.wait()
            with suppress(asyncio.CancelledError):
                await ctx.request_info("first?", int, request_id="r1")
            first_swallowed.set()
            await release_first.wait()
            raise asyncio.CancelledError

        @step(replay_key=lambda: "second")
        async def second(ctx: RunContext) -> int:
            second_started.set()
            await first_swallowed.wait()
            second_interrupting.set()
            return await ctx.request_info("second?", int, request_id="r2")

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(first(), second()))

        run_task = asyncio.ensure_future(wf.run(1))
        await second_interrupting.wait()
        await asyncio.sleep(0)
        release_first.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run_task, timeout=5)

    async def test_concurrent_plain_failure_cancels_hanging_sibling(self):
        hanging_finished = asyncio.Event()

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            return await ctx.request_info("y?", int, request_id="y")

        async def fail() -> None:
            await asyncio.sleep(0)
            raise RuntimeError("boom")

        async def hang() -> None:
            try:
                await asyncio.Event().wait()
            finally:
                hanging_finished.set()

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), fail(), hang()))

        with pytest.raises(RuntimeError, match="boom"):
            await asyncio.wait_for(wf.run(1), timeout=5)

        assert hanging_finished.is_set()

    async def test_step_failure_spawned_during_settlement_replaces_pause(self):
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        release_sibling = asyncio.Event()
        child_started = asyncio.Event()

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("y?", int, request_id="y")

        @step(replay_key=lambda: "child")
        async def child() -> None:
            child_started.set()
            raise RuntimeError("boom")

        @step(replay_key=lambda: "sibling")
        async def sibling() -> str:
            sibling_started.set()
            await release_sibling.wait()
            asyncio.create_task(child())
            await child_started.wait()
            return "done"

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), sibling()))

        run_task = asyncio.ensure_future(wf.run(1))
        await interrupting.wait()
        await asyncio.sleep(0)
        release_sibling.set()

        with pytest.raises(RuntimeError, match="boom"):
            await run_task

    async def test_handled_child_failure_during_settlement_does_not_replace_pause(self):
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        release_sibling = asyncio.Event()

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("y?", int, request_id="y")

        async def child() -> None:
            raise RuntimeError("handled child")

        @step(replay_key=lambda: "sibling")
        async def sibling() -> str:
            sibling_started.set()
            await release_sibling.wait()
            child_task = asyncio.create_task(child())
            with suppress(RuntimeError):
                await child_task
            return "done"

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), sibling()))

        run_task = asyncio.ensure_future(wf.run(1))
        await interrupting.wait()
        release_sibling.set()
        paused = await run_task

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS

    async def test_unawaited_child_of_settled_sibling_is_cancelled(self):
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        release_sibling = asyncio.Event()
        background_started = asyncio.Event()
        background_finished = asyncio.Event()
        background_task: asyncio.Task[None] | None = None

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("y?", int, request_id="y")

        async def background() -> None:
            background_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                background_finished.set()

        @step(replay_key=lambda: "sibling")
        async def sibling() -> str:
            nonlocal background_task
            sibling_started.set()
            await release_sibling.wait()
            background_task = asyncio.create_task(background())
            await background_started.wait()
            return "done"

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), sibling()))

        run_task = asyncio.ensure_future(wf.run(1))
        await interrupting.wait()
        release_sibling.set()
        paused = await asyncio.wait_for(run_task, timeout=5)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert background_task is not None
        assert background_task.cancelled()
        assert background_finished.is_set()

    async def test_gather_return_exceptions_does_not_expose_interruption(self):
        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            return await ctx.request_info("y?", int, request_id="y")

        @built_workflow
        async def wf(_: int) -> list[object]:
            return list(await asyncio.gather(ask(), return_exceptions=True))

        paused = await wf.run(1)
        resumed = await wf.run(responses={"y": 5})

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert paused.get_outputs() == []
        assert resumed.get_outputs() == [[5]]

    async def test_step_cannot_cache_swallowed_interruption(self):
        calls = 0

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int | str:
            nonlocal calls
            calls += 1
            try:
                return await ctx.request_info("y?", int, request_id="y")
            except asyncio.CancelledError:
                return "fallback"

        @built_workflow
        async def wf(_: int) -> int | str:
            return await ask()

        paused = await wf.run(1)
        resumed = await wf.run(responses={"y": 5})

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert paused.get_outputs() == []
        assert resumed.get_outputs() == [5]
        assert calls == 2

    async def test_step_cannot_cache_descendant_swallowed_interruption(self):
        calls = 0

        async def child(ctx: RunContext) -> int:
            return await ctx.request_info("y?", int, request_id="y")

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int | BaseException:
            nonlocal calls
            calls += 1
            return (await asyncio.gather(child(ctx), return_exceptions=True))[0]

        @built_workflow
        async def wf(_: int) -> int | BaseException:
            return await ask()

        paused = await wf.run(1)
        resumed = await wf.run(responses={"y": 5})

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert paused.get_outputs() == []
        assert resumed.get_outputs() == [5]
        assert calls == 2

    async def test_step_after_swallowed_interruption_does_not_self_await(self):
        after_calls = 0

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            return await ctx.request_info("y?", int, request_id="y")

        @step(replay_key=lambda: "after")
        async def after() -> str:
            nonlocal after_calls
            after_calls += 1
            return "done"

        @built_workflow
        async def wf(_: int) -> list[object]:
            values: list[object] = list(await asyncio.gather(ask(), return_exceptions=True))
            values.append(await after())
            return values

        paused = await asyncio.wait_for(wf.run(1), timeout=1)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert paused.get_outputs() == []
        assert after_calls == 0

    async def test_state_after_swallowed_interruption_is_not_committed(self):
        @built_workflow
        async def wf(_: int, ctx: RunContext) -> str:
            with suppress(asyncio.CancelledError):
                await ctx.request_info("continue?", int, request_id="r")
            ctx.set_state("phase", "after")
            return ctx.get_state("phase")

        paused = await wf.run(1)

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert wf._last_state == {}  # pyright: ignore[reportPrivateUsage]

        resumed = await wf.run(responses={"r": 1})
        assert resumed.get_outputs() == ["after"]

    async def test_task_group_hitl_interrupt_is_handled(self):
        storage = InMemoryCheckpointStorage()
        sibling_started = asyncio.Event()
        interrupting = asyncio.Event()
        release_sibling = asyncio.Event()
        sibling_cancelled = False
        sibling_calls = 0

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await sibling_started.wait()
            interrupting.set()
            return await ctx.request_info("y?", int, request_id="y")

        @step(replay_key=lambda: "sibling")
        async def sibling() -> str:
            nonlocal sibling_calls, sibling_cancelled
            sibling_calls += 1
            sibling_started.set()
            try:
                await release_sibling.wait()
            except asyncio.CancelledError:
                sibling_cancelled = True
                raise
            return f"answer #{sibling_calls}"

        @built_workflow(checkpoint_storage=storage)
        async def wf(_: int) -> list[object]:
            task_group_type = cast(Any, asyncio).TaskGroup
            async with task_group_type() as group:
                ask_task = group.create_task(ask())
                sibling_task = group.create_task(sibling())
            return [ask_task.result(), sibling_task.result()]

        initial_task = asyncio.ensure_future(wf.run(1))
        await interrupting.wait()
        await asyncio.sleep(0)
        assert not initial_task.done()
        assert not sibling_cancelled
        release_sibling.set()

        paused = await initial_task
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        pause_checkpoint = checkpoints[-1]
        resumed = await wf.run(responses={"y": 5})

        assert paused.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        assert "answer #1" in pause_checkpoint.state["_step_cache"].values()
        assert resumed.get_outputs() == [[5, "answer #1"]]
        assert sibling_calls == 1

    async def test_task_group_real_failure_excludes_internal_interrupt(self):
        started = 0
        all_started = asyncio.Event()
        release = asyncio.Event()

        async def rendezvous() -> None:
            nonlocal started
            started += 1
            if started == 2:
                all_started.set()
            await release.wait()

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> int:
            await rendezvous()
            return await ctx.request_info("y?", int, request_id="y")

        @step(replay_key=lambda: "fail")
        async def fail() -> None:
            await rendezvous()
            raise ValueError("boom")

        @built_workflow
        async def wf(_: int) -> None:
            task_group_type = cast(Any, asyncio).TaskGroup
            async with task_group_type() as group:
                group.create_task(ask())
                group.create_task(fail())
                await all_started.wait()
                release.set()

        with pytest.raises(Exception) as exc_info:
            await wf.run(1)

        assert "boom" in repr(exc_info.value)
        assert "WorkflowInterrupted" not in repr(exc_info.value)

    def test_replay_state_helpers_restore_and_clear_the_full_bundle(self):
        """Replay helpers keep message, caches, state, and pending IDs together."""

        @built_workflow
        async def wf(data: str) -> str:
            return data

        source_ctx = _RunContext("wf")
        source_ctx._step_cache = {"seed_state::0": "seeded"}
        source_ctx._step_cache_auto_request_info_counts = {"seed_state::0": 1}
        source_ctx._state = {"marker": "ok"}
        source_ctx._pending_requests = {
            "r1": WorkflowEvent.request_info(
                request_id="r1",
                source_executor_id="wf",
                request_data="question",
                response_type=str,
            )
        }

        wf._capture_replay_state(source_ctx, "input")

        restored_ctx = _RunContext("wf")
        assert wf._restore_replay_state(restored_ctx) == "input"
        assert restored_ctx._step_cache == source_ctx._step_cache
        assert restored_ctx._step_cache_auto_request_info_counts == source_ctx._step_cache_auto_request_info_counts
        assert restored_ctx._state == source_ctx._state
        assert wf._last_pending_request_ids == {"r1"}

        wf._clear_replay_state()

        assert wf._last_message is None
        assert wf._last_step_cache == {}
        assert wf._last_step_cache_auto_request_info_counts == {}
        assert wf._last_state == {}
        assert wf._last_pending_request_ids == set()

    async def test_response_only_resume_restores_state_from_cached_step(self):
        """Response-only HITL resumes must preserve state written before a cached step."""
        seed_calls = 0

        @step(replay_key=lambda: "seed")
        async def seed_state(ctx: RunContext) -> str:
            nonlocal seed_calls
            seed_calls += 1
            ctx.set_state("marker", "ok")
            return "seeded"

        @built_workflow
        async def wf(data: str, ctx: RunContext) -> str:
            value = await seed_state()
            answer = await ctx.request_info("question", response_type=str, request_id="r1")
            return f"{ctx.get_state('marker', 'MISSING')}:{value}:{answer}"

        result1 = await wf.run("input")
        assert result1.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS

        result2 = await wf.run(responses={"r1": "ok"})

        assert seed_calls == 1
        assert result2.get_outputs() == ["ok:seeded:ok"]

    async def test_preceding_step_bypassed_on_hitl_resume(self):
        """When a step after a completed step calls request_info and interrupts,
        resuming should bypass the first step (cached) and re-execute the HITL step."""
        call_count_a = 0

        @step(replay_key=lambda x: str(x))
        async def step_a(x: int) -> int:
            nonlocal call_count_a
            call_count_a += 1
            return x + 1

        @step
        async def step_b(val: int, ctx: RunContext) -> str:
            feedback = await ctx.request_info({"val": val}, response_type=str, request_id="r1")
            return f"{val}:{feedback}"

        @built_workflow
        async def wf(x: int) -> str:
            a = await step_a(x)
            return await step_b(a)

        # Phase 1: step_a completes, step_b interrupts
        result1 = await wf.run(5)
        assert call_count_a == 1
        assert result1.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS

        # Phase 2: resume — step_a should be bypassed, step_b re-executes
        result2 = await wf.run(responses={"r1": "ok"})
        assert call_count_a == 1  # step_a not called again
        assert result2.get_outputs() == ["6:ok"]

        event_types = [e.type for e in result2]
        assert "executor_bypassed" in event_types

    async def test_hitl_step_with_checkpoint_full_lifecycle(self):
        """Full lifecycle: run -> interrupt -> resume -> checkpoint restore -> all bypassed."""
        storage = InMemoryCheckpointStorage()

        @step
        async def compute(x: int) -> int:
            return x * 10

        @step
        async def review(val: int, ctx: RunContext) -> str:
            feedback = await ctx.request_info({"val": val}, response_type=str, request_id="rev")
            return f"reviewed({val}):{feedback}"

        @built_workflow(checkpoint_storage=storage)
        async def wf(x: int) -> str:
            v = await compute(x)
            return await review(v)

        # Phase 1: interrupt
        result1 = await wf.run(3)
        assert result1.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS

        # Phase 2: resume
        result2 = await wf.run(responses={"rev": "LGTM"})
        assert result2.get_outputs() == ["reviewed(30):LGTM"]

        # Phase 3: restore from latest checkpoint -- both steps should be bypassed
        ckpt_id = (await storage.list_checkpoints(workflow_name="wf"))[-1].checkpoint_id
        result3 = await wf.run(checkpoint_id=ckpt_id)
        assert result3.get_outputs() == ["reviewed(30):LGTM"]

        event_types3 = [e.type for e in result3]
        bypassed = [e for e in result3 if e.type == "executor_bypassed"]
        assert len(bypassed) == 2
        assert "executor_invoked" not in event_types3

    async def test_none_response_in_step_request_info(self):
        """None response inside a @step request_info should warn and return None."""

        @step
        async def needs_feedback(doc: str, ctx: RunContext) -> str:
            val = await ctx.request_info({"doc": doc}, response_type=str, request_id="r1")
            return f"got:{val}"

        @built_workflow
        async def wf(doc: str) -> str:
            return await needs_feedback(doc)

        await wf.run("draft")

        with caplog_context(logging.getLogger("agent_framework._workflows._functional")) as logs:
            result = await wf.run(responses={"r1": None})

        assert result.get_outputs() == ["got:None"]
        assert any("None" in msg and "r1" in msg for msg in logs)

    async def test_step_hitl_does_not_emit_executor_failed(self):
        """WorkflowInterrupted from request_info inside a step should NOT emit executor_failed."""

        @step
        async def hitl_step(x: int, ctx: RunContext) -> str:
            return await ctx.request_info("need data", response_type=str, request_id="r1")

        @built_workflow
        async def wf(x: int) -> str:
            return await hitl_step(x)

        result = await wf.run(1)
        event_types = [e.type for e in result]
        assert "executor_failed" not in event_types
        assert result.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS


# ---------------------------------------------------------------------------
# Regression tests for ultrareview findings
# ---------------------------------------------------------------------------


class TestDeterministicAutoRequestId:
    """Regression for bug_001: auto-generated request_info ids must be stable across replay."""

    async def test_auto_request_id_roundtrips_on_resume(self):
        @built_workflow
        async def wf(x: int, ctx: RunContext) -> str:
            # No request_id — framework must generate a deterministic one
            val = await ctx.request_info("need data", response_type=str)
            return f"got:{val}"

        result1 = await wf.run(1)
        assert result1.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        requests = result1.get_request_info_events()
        assert len(requests) == 1
        rid = requests[0].request_id
        assert rid  # non-empty

        # Resume with the id the caller just received.
        result2 = await wf.run(responses={rid: "hello"})
        assert result2.get_final_state() == WorkflowRunState.IDLE
        assert result2.get_outputs() == ["got:hello"]

    async def test_multiple_auto_ids_are_distinct_and_stable(self):
        @built_workflow
        async def wf(x: int, ctx: RunContext) -> str:
            a = await ctx.request_info("first", response_type=str)
            b = await ctx.request_info("second", response_type=str)
            return f"{a}/{b}"

        r1 = await wf.run(1)
        rid1 = r1.get_request_info_events()[0].request_id
        r2 = await wf.run(responses={rid1: "A"})
        rid2 = r2.get_request_info_events()[0].request_id
        assert rid1 != rid2
        r3 = await wf.run(responses={rid1: "A", rid2: "B"})
        assert r3.get_outputs() == ["A/B"]

    async def test_cached_step_preserves_following_auto_request_ids(self):
        call_count = 0

        @step(replay_key=lambda value: str(value))
        async def first_review(value: int, ctx: RunContext) -> str:
            nonlocal call_count
            call_count += 1
            return await ctx.request_info({"step": "first", "value": value}, response_type=str)

        @step
        async def second_review(value: int, ctx: RunContext) -> str:
            return await ctx.request_info({"step": "second", "value": value}, response_type=str)

        @built_workflow
        async def wf(value: int) -> str:
            first = await first_review(value)
            second = await second_review(value)
            return f"{first}/{second}"

        first_run = await wf.run(1)
        first_request_id = first_run.get_request_info_events()[0].request_id
        assert first_request_id == "auto::0"

        second_run = await wf.run(responses={first_request_id: "A"})
        second_request_id = second_run.get_request_info_events()[0].request_id
        assert second_request_id == "auto::1"
        completed_call_count = call_count

        final_run = await wf.run(responses={first_request_id: "A", second_request_id: "B"})

        assert call_count == completed_call_count
        assert final_run.get_outputs() == ["A/B"]

    async def test_concurrent_cached_step_does_not_shift_auto_request_id(self):
        ask_started = asyncio.Event()
        work_calls = 0

        @step(replay_key=lambda: "work")
        async def work() -> str:
            nonlocal work_calls
            work_calls += 1
            await ask_started.wait()
            return "work"

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> str:
            ask_started.set()
            return await ctx.request_info("question", response_type=str)

        @built_workflow
        async def wf(_: int) -> list[str]:
            return list(await asyncio.gather(work(), ask()))

        paused = await wf.run(1)
        request_id = paused.get_request_info_events()[0].request_id
        assert request_id == "auto::0"
        assert work_calls == 1

        resumed = await wf.run(responses={request_id: "answer"})

        assert resumed.get_final_state() == WorkflowRunState.IDLE
        assert resumed.get_outputs() == [["work", "answer"]]
        assert work_calls == 1

    async def test_step_auto_request_id_mapping_survives_fresh_checkpoint_restore(self):
        storage = InMemoryCheckpointStorage()
        ask_started = asyncio.Event()
        work_calls = 0

        @step(replay_key=lambda: "work")
        async def work() -> str:
            nonlocal work_calls
            work_calls += 1
            await ask_started.wait()
            return "work"

        @step(replay_key=lambda: "ask")
        async def ask(ctx: RunContext) -> str:
            ask_started.set()
            return await ctx.request_info("question", response_type=str)

        async def run_workflow(_: int) -> list[str]:
            return list(await asyncio.gather(work(), ask()))

        first_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        paused = await first_workflow.run(1)
        request_id = paused.get_request_info_events()[0].request_id
        checkpoints = await storage.list_checkpoints(workflow_name=first_workflow.name)
        checkpoint_id = checkpoints[-1].checkpoint_id

        restored_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        resumed = await restored_workflow.run(checkpoint_id=checkpoint_id, responses={request_id: "answer"})

        assert resumed.get_final_state() == WorkflowRunState.IDLE
        assert resumed.get_outputs() == [["work", "answer"]]
        assert work_calls == 1

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("resume_from_checkpoint", [False, True])
    async def test_cached_parent_does_not_shift_request_id(self, stream: bool, resume_from_checkpoint: bool) -> None:
        storage = InMemoryCheckpointStorage() if resume_from_checkpoint else None
        parent_calls = 0

        @step
        async def ask(ctx: RunContext) -> str:
            if ctx.get_state("inside_parent"):
                raise LookupError("optional nested lookup")
            return await ctx.request_info("question", response_type=str)

        @step(replay_key=lambda: "parent")
        async def parent(ctx: RunContext) -> None:
            nonlocal parent_calls
            parent_calls += 1
            ctx.set_state("inside_parent", True)
            try:
                await ask()
            except LookupError:
                pass
            finally:
                ctx.set_state("inside_parent", False)

        async def run_workflow(_: int) -> str:
            await parent()
            return await ask()

        definition = workflow()(run_workflow)
        wf = definition.build(checkpoint_storage=storage)
        if stream:
            requests = [event async for event in wf.run(1, stream=True) if event.type == "request_info"]
        else:
            paused = await wf.run(1)
            requests = paused.get_request_info_events()
        (request,) = requests

        checkpoint_id = None
        if storage is not None:
            checkpoint = (await storage.list_checkpoints(workflow_name=wf.name))[-1]
            checkpoint_id = checkpoint.checkpoint_id
            wf = definition.build(checkpoint_storage=storage)

        responses = {request.request_id: "answer"}
        if stream:
            events = [event async for event in wf.run(responses=responses, checkpoint_id=checkpoint_id, stream=True)]
            assert not any(event.type == "request_info" for event in events)
            assert [event.data for event in events if event.type == "output"] == ["answer"]
        else:
            resumed = await wf.run(responses=responses, checkpoint_id=checkpoint_id)
            assert not resumed.get_request_info_events()
            assert resumed.get_outputs() == ["answer"]
        assert parent_calls == 1

    async def test_cached_identical_sibling_step_keeps_its_request_position(self) -> None:
        @step
        async def ask(ctx: RunContext) -> str:
            return await ctx.request_info("question", response_type=str)

        @built_workflow
        async def wf(_: int) -> list[str]:
            return [await ask(), await ask()]

        paused = await wf.run(1)
        (first_request,) = paused.get_request_info_events()
        paused = await wf.run(responses={first_request.request_id: "first"})
        (second_request,) = paused.get_request_info_events()
        assert second_request.request_id != first_request.request_id

        resumed = await wf.run(responses={second_request.request_id: "second"})
        assert not resumed.get_request_info_events()
        assert resumed.get_outputs() == [["first", "second"]]

    async def test_concurrent_step_auto_request_ids_are_stable_when_execution_order_changes(self):
        @step(replay_key=lambda: "first")
        async def first(ctx: RunContext) -> str:
            return await ctx.request_info("first question", response_type=str)

        @step(replay_key=lambda: "second")
        async def second(ctx: RunContext) -> str:
            return await ctx.request_info("second question", response_type=str)

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> list[str]:
            run_count = ctx.get_state("run_count") or 0
            ctx.set_state("run_count", run_count + 1)
            if run_count == 0:
                return list(await asyncio.gather(first(), second()))
            return list(await asyncio.gather(second(), first()))

        first_pause = await wf.run(1)
        first_request_id = first_pause.get_request_info_events()[0].request_id
        assert first_request_id == "auto::0"

        second_pause = await wf.run(responses={first_request_id: "first answer"})
        second_request_id = second_pause.get_request_info_events()[0].request_id
        assert second_request_id == "auto::1"

        resumed = await wf.run(responses={first_request_id: "first answer", second_request_id: "second answer"})

        assert resumed.get_final_state() == WorkflowRunState.IDLE
        assert resumed.get_outputs() == [["second answer", "first answer"]]

    @pytest.mark.parametrize("resume_from_checkpoint", [False, True])
    async def test_step_auto_request_id_changes_when_step_arguments_change(self, resume_from_checkpoint: bool):
        storage = InMemoryCheckpointStorage()

        @step
        async def ask(attempt: int, ctx: RunContext) -> str:
            return await ctx.request_info({"attempt": attempt}, response_type=str)

        async def run_workflow(_: int, ctx: RunContext) -> str:
            attempt = (ctx.get_state("attempt") or 0) + 1
            ctx.set_state("attempt", attempt)
            answer = await ask(attempt)
            return f"{attempt}:{answer}"

        paused_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        paused = await paused_workflow.run(1)
        request_id = paused.get_request_info_events()[0].request_id
        assert request_id == "auto::0"

        if resume_from_checkpoint:
            checkpoint = (await storage.list_checkpoints(workflow_name=paused_workflow.name))[-1]
            restored_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
            replayed = await restored_workflow.run(
                checkpoint_id=checkpoint.checkpoint_id, responses={request_id: "answer"}
            )
        else:
            replayed = await paused_workflow.run(responses={request_id: "answer"})

        assert replayed.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        replayed_request = replayed.get_request_info_events()[0]
        assert replayed_request.request_id == "auto::1"
        assert replayed_request.data == {"attempt": 2}
        assert replayed.get_outputs() == []

    async def test_reordered_concurrent_step_calls_keep_their_own_answers(self):
        @step
        async def ask(topic: str, ctx: RunContext) -> str:
            return await ctx.request_info(topic, response_type=str)

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> list[str]:
            run_count = ctx.get_state("run_count") or 0
            ctx.set_state("run_count", run_count + 1)
            topics = ["a", "b"] if run_count == 0 else ["b", "a"]
            return list(await asyncio.gather(*(ask(topic) for topic in topics)))

        responses: dict[str, str] = {}
        result = await wf.run(1)
        while result.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS:
            for request in result.get_request_info_events():
                responses[request.request_id] = f"answer-{request.data}"
            result = await wf.run(responses=dict(responses))

        assert result.get_outputs() == [["answer-b", "answer-a"]]

    @pytest.mark.parametrize("stream", [False, True])
    async def test_auto_request_id_without_active_scope_raises(self, stream: bool):
        async def run_workflow(_: int, ctx: RunContext) -> str:
            isolated_request = asyncio.create_task(
                ctx.request_info("question", response_type=str),
                context=contextvars.Context(),
            )
            return await isolated_request

        wf = workflow()(run_workflow).build()
        request_events: list[WorkflowEvent[Any]] = []

        if stream:
            with pytest.raises(ValueError, match="without an active workflow or step scope.*request_id"):
                async for event in wf.run(1, stream=True):
                    request_events.append(event)
        else:
            with pytest.raises(ValueError, match="without an active workflow or step scope.*request_id"):
                await wf.run(1)

        assert not any(event.type == "request_info" for event in request_events)

    @pytest.mark.parametrize("stream", [False, True])
    async def test_auto_request_id_without_active_scope_does_not_consume_response(self, stream: bool):
        storage = InMemoryCheckpointStorage()

        async def run_workflow(_: int, ctx: RunContext) -> str:
            await ctx.request_info("first", response_type=str, request_id="first")
            return await asyncio.create_task(
                ctx.request_info("isolated", response_type=str),
                context=contextvars.Context(),
            )

        wf = workflow()(run_workflow).build(checkpoint_storage=storage)
        paused = await wf.run(1)
        assert paused.get_request_info_events()[0].request_id == "first"

        responses = {"first": "answer", "auto::0": "must not be reused"}
        request_events: list[WorkflowEvent[Any]] = []
        if stream:
            with pytest.raises(ValueError, match="without an active workflow or step scope.*request_id"):
                async for event in wf.run(responses=responses, stream=True):
                    request_events.append(event)
        else:
            with pytest.raises(ValueError, match="without an active workflow or step scope.*request_id"):
                await wf.run(responses=responses)

        assert not any(event.type == "request_info" for event in request_events)

    @pytest.mark.parametrize("stream", [False, True])
    async def test_legacy_checkpoint_paused_at_unscoped_auto_request_can_be_answered(self, stream: bool):
        from agent_framework import WorkflowCheckpoint

        storage = InMemoryCheckpointStorage()

        async def run_workflow(_: int, ctx: RunContext) -> str:
            return await asyncio.create_task(
                ctx.request_info("isolated", response_type=str),
                context=contextvars.Context(),
            )

        wf = workflow()(run_workflow).build(checkpoint_storage=storage)
        # A checkpoint written by a release that predates scoped request IDs, paused at auto::0.
        checkpoint = WorkflowCheckpoint(
            workflow_name=wf.name,
            graph_signature_hash=wf._legacy_graph_signature_hash,  # pyright: ignore[reportPrivateUsage]
            state={"_step_cache": {}, "_step_cache_auto_request_info_counts": {}, "_original_message": 1},
            pending_request_info_events={
                "auto::0": WorkflowEvent.request_info(
                    request_id="auto::0",
                    source_executor_id=wf.name,
                    request_data="isolated",
                    response_type=str,
                )
            },
        )
        checkpoint_id = await storage.save(checkpoint)

        responses = {"auto::0": "answer"}
        if stream:
            events = [event async for event in wf.run(checkpoint_id=checkpoint_id, responses=responses, stream=True)]
            outputs = [event.data for event in events if event.type == "output"]
            assert not any(event.type == "request_info" for event in events)
        else:
            result = await wf.run(checkpoint_id=checkpoint_id, responses=responses)
            assert result.get_final_state() == WorkflowRunState.IDLE
            outputs = result.get_outputs()

        assert outputs == ["answer"]

    @pytest.mark.parametrize("resume_from_checkpoint", [False, True])
    async def test_explicit_request_id_without_active_scope_replays(self, resume_from_checkpoint: bool):
        storage = InMemoryCheckpointStorage()

        async def run_workflow(_: int, ctx: RunContext) -> str:
            isolated_request = asyncio.create_task(
                ctx.request_info("question", response_type=str, request_id="detached:question"),
                context=contextvars.Context(),
            )
            return await isolated_request

        paused_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        paused = await paused_workflow.run(1)
        request_id = paused.get_request_info_events()[0].request_id
        assert request_id == "detached:question"

        if resume_from_checkpoint:
            checkpoint = (await storage.list_checkpoints(workflow_name=paused_workflow.name))[-1]
            restored_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
            resumed = await restored_workflow.run(
                checkpoint_id=checkpoint.checkpoint_id, responses={request_id: "answer"}
            )
        else:
            resumed = await paused_workflow.run(responses={request_id: "answer"})

        assert resumed.get_final_state() == WorkflowRunState.IDLE
        assert resumed.get_outputs() == ["answer"]

    async def test_child_task_inherits_scope_for_auto_request_id(self):
        async def run_workflow(_: int, ctx: RunContext) -> str:
            return await asyncio.create_task(ctx.request_info("question", response_type=str))

        wf = workflow()(run_workflow).build()
        paused = await wf.run(1)
        request_id = paused.get_request_info_events()[0].request_id

        assert request_id == "auto::0"

        resumed = await wf.run(responses={request_id: "answer"})

        assert resumed.get_final_state() == WorkflowRunState.IDLE
        assert resumed.get_outputs() == ["answer"]

    @pytest.mark.parametrize("stream", [False, True])
    async def test_child_task_can_request_after_step_scope_exits(self, stream: bool):
        release_child = asyncio.Event()
        child_tasks: list[asyncio.Task[str]] = []

        @step(replay_key=lambda: "start-child")
        async def start_child(ctx: RunContext) -> None:
            async def ask() -> str:
                await release_child.wait()
                return await ctx.request_info("question", response_type=str)

            child_tasks.append(asyncio.create_task(ask()))

        async def run_workflow(_: int) -> str:
            await start_child()
            release_child.set()
            return await child_tasks[-1]

        wf = workflow()(run_workflow).build()

        if stream:
            events = [event async for event in wf.run(1, stream=True)]
            requests = [event for event in events if event.type == "request_info"]
        else:
            result = await wf.run(1)
            requests = result.get_request_info_events()

        assert [request.request_id for request in requests] == ["auto::0"]

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("resume_from_checkpoint", [False, True])
    @pytest.mark.parametrize("via_callback", [False, True], ids=["direct", "call_soon"])
    async def test_child_task_consumes_answer_after_step_scope_exits(
        self, stream: bool, resume_from_checkpoint: bool, via_callback: bool
    ):
        storage = InMemoryCheckpointStorage() if resume_from_checkpoint else None

        def replay_key(_spawn: Callable[[bool], asyncio.Future[asyncio.Task[str]]]) -> str:
            return "start-child"

        @step(replay_key=replay_key)
        async def start_child(spawn: Callable[[bool], asyncio.Future[asyncio.Task[str]]], ctx: RunContext) -> None:
            first_run = not ctx.get_state("started")
            ctx.set_state("started", True)
            child_ready = spawn(first_run)
            if first_run:
                # Pause before the step completes so replay executes the same step again.
                child = await child_ready
                await child

        async def run_workflow(_: int, ctx: RunContext) -> str:
            release_child = asyncio.Event()
            loop = asyncio.get_running_loop()
            child_ready: asyncio.Future[asyncio.Task[str]] = loop.create_future()

            async def ask() -> str:
                await release_child.wait()
                return await ctx.request_info("question", response_type=str)

            def spawn(ask_before_return: bool) -> asyncio.Future[asyncio.Task[str]]:
                def create_child() -> None:
                    child_ready.set_result(asyncio.create_task(ask()))
                    if ask_before_return:
                        release_child.set()

                if via_callback:
                    loop.call_soon(create_child)
                else:
                    create_child()
                return child_ready

            await start_child(spawn)
            child = await child_ready
            release_child.set()
            return await child

        definition = workflow()(run_workflow)
        wf = definition.build(checkpoint_storage=storage)
        if stream:
            requests = [event async for event in wf.run(1, stream=True) if event.type == "request_info"]
        else:
            paused = await wf.run(1)
            requests = paused.get_request_info_events()
        (request,) = requests
        responses = {request.request_id: "answer"}

        checkpoint_id = None
        if storage is not None:
            checkpoint = (await storage.list_checkpoints(workflow_name=wf.name))[-1]
            checkpoint_id = checkpoint.checkpoint_id
            wf = definition.build(checkpoint_storage=storage)

        if stream:
            events = [event async for event in wf.run(responses=responses, checkpoint_id=checkpoint_id, stream=True)]
            assert not any(event.type == "request_info" for event in events)
            assert [event.data for event in events if event.type == "output"] == ["answer"]
        else:
            resumed = await wf.run(responses=responses, checkpoint_id=checkpoint_id)
            assert not resumed.get_request_info_events()
            assert resumed.get_final_state() == WorkflowRunState.IDLE
            assert resumed.get_outputs() == ["answer"]

    async def test_callback_child_cannot_emit_new_request_after_step_is_cached(self):
        @step(replay_key=lambda _spawn: "schedule-child")
        async def schedule_child(spawn: Callable[[], None]) -> None:
            asyncio.get_running_loop().call_soon(spawn)

        @built_workflow
        async def wf(_: int, ctx: RunContext) -> str:
            child_ready: asyncio.Future[asyncio.Task[str]] = asyncio.get_running_loop().create_future()

            async def ask() -> str:
                return await ctx.request_info("question", response_type=str)

            def spawn() -> None:
                child_ready.set_result(asyncio.create_task(ask()))

            await schedule_child(spawn)
            child = await child_ready
            return await child

        events: list[WorkflowEvent[Any]] = []
        with pytest.raises(ValueError, match="cannot emit a new automatic request"):
            async for event in wf.run(1, stream=True):
                events.append(event)
        assert not any(event.type == "request_info" for event in events)

    @pytest.mark.parametrize("via_callback", [False, True], ids=["direct", "call_soon"])
    async def test_child_task_cannot_request_with_inherited_scope_after_workflow_returns(self, via_callback: bool):
        release_child = asyncio.Event()
        loop = asyncio.get_running_loop()
        child_ready: asyncio.Future[asyncio.Task[str]] = loop.create_future()

        @step(replay_key=lambda: "start-child")
        async def start_child(ctx: RunContext) -> None:
            async def ask() -> str:
                await release_child.wait()
                return await ctx.request_info("too late", response_type=str)

            def create_child() -> None:
                child_ready.set_result(asyncio.create_task(ask()))

            if via_callback:
                loop.call_soon(create_child)
            else:
                create_child()

        async def run_workflow(_: int) -> str:
            await start_child()
            await child_ready
            return "finished"

        result = await workflow()(run_workflow).build().run(1)
        assert result.get_outputs() == ["finished"]

        release_child.set()
        with pytest.raises(ValueError, match="without an active workflow or step scope"):
            child = await child_ready
            await child

    @pytest.mark.parametrize("isolated", [False, True])
    async def test_parallel_requests_with_explicit_ids_survive_reordering(self, isolated: bool) -> None:
        async def ask(ctx: RunContext, topic: str, delay: float) -> str:
            await asyncio.sleep(delay)
            return await ctx.request_info(topic, response_type=str, request_id=f"question:{topic}")

        async def run_workflow(_: int, ctx: RunContext) -> list[str]:
            run_count = ctx.get_state("run_count") or 0
            ctx.set_state("run_count", run_count + 1)
            first = run_count == 0
            loop = asyncio.get_running_loop()
            task_a = loop.create_task(
                ask(ctx, "A", 0 if first else 0.01),
                context=contextvars.Context() if isolated else None,
            )
            task_b = loop.create_task(
                ask(ctx, "B", 0.01 if first else 0),
                context=contextvars.Context() if isolated else None,
            )
            return list(await asyncio.gather(task_a, task_b))

        wf = workflow()(run_workflow).build()
        responses: dict[str, str] = {}
        request_order: list[str] = []
        result = await wf.run(1)
        while result.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS:
            for request in result.get_request_info_events():
                assert request.request_id in {"question:A", "question:B"}
                request_order.append(request.request_id)
                responses[request.request_id] = f"answer-{request.data}"
            result = await wf.run(responses=dict(responses))

        assert request_order == ["question:A", "question:B"]
        assert result.get_final_state() == WorkflowRunState.IDLE
        assert result.get_outputs() == [["answer-A", "answer-B"]]

    async def test_legacy_checkpoint_request_info_counts_remain_supported(self):
        storage = InMemoryCheckpointStorage()

        @step(replay_key=lambda: "first")
        async def first(ctx: RunContext) -> str:
            return await ctx.request_info("first question", response_type=str)

        @step(replay_key=lambda: "second")
        async def second(ctx: RunContext) -> str:
            return await ctx.request_info("second question", response_type=str)

        async def run_workflow(_: int) -> str:
            return f"{await first()}/{await second()}"

        initial_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        first_pause = await initial_workflow.run(1)
        first_request_id = first_pause.get_request_info_events()[0].request_id
        second_pause = await initial_workflow.run(responses={first_request_id: "A"})
        second_request_id = second_pause.get_request_info_events()[0].request_id

        checkpoint = (await storage.list_checkpoints(workflow_name=initial_workflow.name))[-1]
        checkpoint.state.pop("_auto_request_info_ids_by_scope")
        checkpoint.state.pop("_auto_request_info_index")
        legacy_hash = initial_workflow._legacy_graph_signature_hash  # pyright: ignore[reportPrivateUsage]
        checkpoint.graph_signature_hash = legacy_hash
        first_step_cache_key = next(iter(checkpoint.state["_step_cache"]))
        checkpoint.state["_step_cache_auto_request_info_counts"] = {first_step_cache_key: 1}
        legacy_checkpoint_id = await storage.save(checkpoint)

        restored_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        resumed = await restored_workflow.run(
            checkpoint_id=legacy_checkpoint_id,
            responses={second_request_id: "B"},
        )

        assert resumed.get_final_state() == WorkflowRunState.IDLE
        assert resumed.get_outputs() == ["A/B"]

    async def test_scoped_request_id_checkpoints_are_rejected_by_legacy_readers(self, monkeypatch: pytest.MonkeyPatch):
        storage = InMemoryCheckpointStorage()

        async def run_workflow(_: int, ctx: RunContext) -> str:
            return await ctx.request_info("question", response_type=str)

        wf = workflow()(run_workflow).build(checkpoint_storage=storage)
        paused = await wf.run(1)
        request_id = paused.get_request_info_events()[0].request_id
        checkpoint = (await storage.list_checkpoints(workflow_name=wf.name))[-1]
        assert "_auto_request_info_ids_by_scope" in checkpoint.state

        # Readers that predate scoped IDs compute only the legacy signature.
        workflow_type = type(wf)
        compute_signature_hashes = workflow_type._compute_signature_hashes  # pyright: ignore[reportPrivateUsage]

        def legacy_reader_signature_hashes(self: Any, *args: Any, **kwargs: Any) -> tuple[str, str]:
            _, legacy_hash = compute_signature_hashes(self, *args, **kwargs)
            return legacy_hash, legacy_hash

        monkeypatch.setattr(workflow_type, "_compute_signature_hashes", legacy_reader_signature_hashes)
        legacy_reader = workflow()(run_workflow).build(checkpoint_storage=storage)

        with pytest.raises(ValueError, match="not compatible"):
            await legacy_reader.run(checkpoint_id=checkpoint.checkpoint_id, responses={request_id: "answer"})

    async def test_scoped_signature_checkpoint_without_scoped_ids_is_rejected(self):
        storage = InMemoryCheckpointStorage()

        async def run_workflow(_: int, ctx: RunContext) -> str:
            return await ctx.request_info("question", response_type=str)

        wf = workflow()(run_workflow).build(checkpoint_storage=storage)
        paused = await wf.run(1)
        request_id = paused.get_request_info_events()[0].request_id

        checkpoint = (await storage.list_checkpoints(workflow_name=wf.name))[-1]
        checkpoint.state.pop("_auto_request_info_ids_by_scope")
        checkpoint.state.pop("_auto_request_info_index")
        checkpoint_id = await storage.save(checkpoint)

        restored_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        with pytest.raises(ValueError, match="missing scoped request IDs"):
            await restored_workflow.run(checkpoint_id=checkpoint_id, responses={request_id: "answer"})

    async def test_run_resumed_from_legacy_checkpoint_keeps_legacy_signature(self):
        storage = InMemoryCheckpointStorage()

        @step(replay_key=lambda: "first")
        async def first(ctx: RunContext) -> str:
            return await ctx.request_info("first question", response_type=str)

        @step(replay_key=lambda: "second")
        async def second(ctx: RunContext) -> str:
            return await ctx.request_info("second question", response_type=str)

        async def run_workflow(_: int) -> str:
            return f"{await first()}/{await second()}"

        initial_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        first_pause = await initial_workflow.run(1)
        first_request_id = first_pause.get_request_info_events()[0].request_id

        checkpoint = (await storage.list_checkpoints(workflow_name=initial_workflow.name))[-1]
        checkpoint.state.pop("_auto_request_info_ids_by_scope")
        checkpoint.state.pop("_auto_request_info_index")
        legacy_hash = initial_workflow._legacy_graph_signature_hash  # pyright: ignore[reportPrivateUsage]
        checkpoint.graph_signature_hash = legacy_hash
        legacy_checkpoint_id = await storage.save(checkpoint)

        restored_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        second_pause = await restored_workflow.run(
            checkpoint_id=legacy_checkpoint_id,
            responses={first_request_id: "A"},
        )

        assert second_pause.get_final_state() == WorkflowRunState.IDLE_WITH_PENDING_REQUESTS
        latest = (await storage.list_checkpoints(workflow_name=restored_workflow.name))[-1]
        assert latest.checkpoint_id != legacy_checkpoint_id
        assert latest.graph_signature_hash == legacy_hash
        assert "_auto_request_info_ids_by_scope" not in latest.state

    async def test_checkpoint_without_scoped_ids_keeps_legacy_signature(self):
        storage = InMemoryCheckpointStorage()

        @step
        async def double(value: int) -> int:
            return value * 2

        async def run_workflow(value: int) -> int:
            return await double(value)

        wf = workflow()(run_workflow).build(checkpoint_storage=storage)
        result = await wf.run(1)

        assert result.get_outputs() == [2]
        checkpoints = await storage.list_checkpoints(workflow_name=wf.name)
        assert checkpoints
        legacy_hash = wf._legacy_graph_signature_hash  # pyright: ignore[reportPrivateUsage]
        assert all(checkpoint.graph_signature_hash == legacy_hash for checkpoint in checkpoints)

    async def test_explicit_id_checkpoint_keeps_legacy_signature_until_scoped_id_is_allocated(self):
        storage = InMemoryCheckpointStorage()

        @step(replay_key=lambda: "explicit")
        async def explicit_question(ctx: RunContext) -> str:
            return await ctx.request_info("explicit question", response_type=str, request_id="explicit")

        @step(replay_key=lambda: "automatic")
        async def automatic_question(ctx: RunContext) -> str:
            return await ctx.request_info("automatic question", response_type=str)

        async def run_workflow(_: int) -> str:
            return f"{await explicit_question()}/{await automatic_question()}"

        initial_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        first_pause = await initial_workflow.run(1)
        assert [event.request_id for event in first_pause.get_request_info_events()] == ["explicit"]
        explicit_checkpoint = (await storage.list_checkpoints(workflow_name=initial_workflow.name))[-1]
        legacy_hash = initial_workflow._legacy_graph_signature_hash  # pyright: ignore[reportPrivateUsage]
        assert explicit_checkpoint.graph_signature_hash == legacy_hash

        # A new worker restoring that legacy-signed checkpoint stays in scoped mode.
        restored_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        second_pause = await restored_workflow.run(
            checkpoint_id=explicit_checkpoint.checkpoint_id,
            responses={"explicit": "A"},
        )
        automatic_request_id = second_pause.get_request_info_events()[0].request_id
        scoped_checkpoint = (await storage.list_checkpoints(workflow_name=restored_workflow.name))[-1]
        assert scoped_checkpoint.graph_signature_hash == restored_workflow.graph_signature_hash
        assert any(scoped_checkpoint.state["_auto_request_info_ids_by_scope"].values())

        resumed_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        resumed = await resumed_workflow.run(
            checkpoint_id=scoped_checkpoint.checkpoint_id,
            responses={automatic_request_id: "B"},
        )
        assert resumed.get_outputs() == ["A/B"]

    async def test_legacy_signature_checkpoint_with_scoped_ids_is_rejected(self):
        storage = InMemoryCheckpointStorage()

        async def run_workflow(_: int, ctx: RunContext) -> str:
            return await ctx.request_info("question", response_type=str)

        wf = workflow()(run_workflow).build(checkpoint_storage=storage)
        paused = await wf.run(1)
        request_id = paused.get_request_info_events()[0].request_id
        checkpoint = (await storage.list_checkpoints(workflow_name=wf.name))[-1]
        checkpoint.graph_signature_hash = wf._legacy_graph_signature_hash  # pyright: ignore[reportPrivateUsage]
        checkpoint_id = await storage.save(checkpoint)

        restored_workflow = workflow()(run_workflow).build(checkpoint_storage=storage)
        with pytest.raises(ValueError, match="require the scoped checkpoint signature"):
            await restored_workflow.run(checkpoint_id=checkpoint_id, responses={request_id: "answer"})


class TestPendingRequestsPruned:
    """Regression for bug_007: resolved requests must be pruned from _pending_requests."""

    async def test_final_checkpoint_no_longer_claims_resolved_requests_pending(self):
        storage = InMemoryCheckpointStorage()

        @built_workflow(checkpoint_storage=storage)
        async def wf(x: int, ctx: RunContext) -> str:
            a = await ctx.request_info("q1", response_type=str, request_id="r1")
            b = await ctx.request_info("q2", response_type=str, request_id="r2")
            return f"{a}/{b}"

        await wf.run(1)
        await wf.run(responses={"r1": "A"})
        result = await wf.run(responses={"r1": "A", "r2": "B"})
        assert result.get_final_state() == WorkflowRunState.IDLE
        # Latest checkpoint must show no pending requests.
        checkpoints = await storage.list_checkpoints(workflow_name="wf")
        assert checkpoints, "expected at least one checkpoint to have been saved"
        final = checkpoints[-1]
        assert final.pending_request_info_events == {}


class TestArityValidation:
    """Regression for merged_bug_003: validate workflow signature arity."""

    def test_multi_non_ctx_param_rejected_at_decoration(self):
        with pytest.raises(ValueError, match="multiple non-RunContext parameters"):

            @workflow
            async def wf(a: str, b: str, ctx: RunContext) -> str:
                return f"{a}+{b}"

    async def test_ctx_only_workflow_with_message_raises_clear_error(self):
        @built_workflow
        async def wf(ctx: RunContext) -> str:
            return "no message used"

        with pytest.raises(ValueError, match="no non-RunContext parameter"):
            await wf.run("important input")

    def test_ctx_only_workflow_decoration_succeeds(self):
        # Decoration must not raise even though the workflow has no
        # message-receiving parameter.  (Running it without a message still
        # requires providing responses or a checkpoint_id — that's
        # _validate_run_params's job, not ours.)
        @built_workflow
        async def wf(ctx: RunContext) -> str:
            return "ok"

        assert wf is not None


class TestKeywordOnlyRunContext:
    """Regression tests for Issue #9324: keyword-only RunContext parameter injection."""

    async def test_workflow_with_keyword_only_run_context(self):
        """A @workflow function with a keyword-only RunContext parameter injects properly."""

        @built_workflow
        async def wf(text: str, *, ctx: RunContext) -> str:
            ctx.set_state("text", text)
            return ctx.get_state("text")

        result = await wf.run("hello")
        assert result.get_outputs() == ["hello"]

    async def test_workflow_with_both_keyword_only_parameters(self):
        """A @workflow function with both message and context keyword-only injects properly."""

        @built_workflow
        async def wf(*, text: str, ctx: RunContext) -> str:
            ctx.set_state("text", text)
            return ctx.get_state("text")

        result = await wf.run("hello")
        assert result.get_outputs() == ["hello"]

    async def test_workflow_with_keyword_only_ctx_named_param(self):
        """An unannotated keyword-only ctx parameter is injected properly."""

        @built_workflow
        async def wf(text: str, *, ctx) -> str:
            ctx.set_state("val", text)
            return ctx.get_state("val")

        result = await wf.run("world")
        assert result.get_outputs() == ["world"]

    async def test_workflow_streaming_with_keyword_only_run_context(self):
        """Streaming mode properly passes keyword-only RunContext parameter."""

        @built_workflow
        async def wf(text: str, *, ctx: RunContext) -> str:
            ctx.set_state("text", text)
            return ctx.get_state("text")

        stream = wf.run("hello", stream=True)
        async for _ in stream:
            pass
        result = await stream.get_final_response()
        assert result.get_outputs() == ["hello"]


class TestStaleResponsesRejected:
    """Regression for bug_014: stale responses after clean completion must be rejected."""

    async def test_responses_after_clean_completion_raise(self):
        @built_workflow
        async def wf(x: int) -> int:
            return x * 2

        await wf.run(5)  # clean completion, no pending requests
        with pytest.raises(ValueError, match="no pending request_info"):
            await wf.run(responses={"stale": "x"})

    async def test_responses_mismatched_key_raises(self):
        @built_workflow
        async def wf(x: int, ctx: RunContext) -> str:
            return await ctx.request_info("q", response_type=str, request_id="r1")

        await wf.run(1)  # interrupts with r1 pending
        with pytest.raises(ValueError, match="do not answer"):
            await wf.run(responses={"definitely_not_r1": "x"})


class TestReservedStateKeys:
    """Regression for bug_017: set_state must reject underscore-prefixed keys."""

    async def test_underscore_key_rejected(self):
        @built_workflow
        async def wf(x: int, ctx: RunContext) -> int:
            ctx.set_state("_private", "user value")
            return x

        with pytest.raises(ValueError, match="reserved for framework"):
            await wf.run(1)

    async def test_normal_key_still_works(self):
        @built_workflow
        async def wf(x: int, ctx: RunContext) -> int:
            ctx.set_state("normal_key", "v")
            assert ctx.get_state("normal_key") == "v"
            return x

        r = await wf.run(1)
        assert r.get_outputs() == [1]


class TestDeepcopyOnCacheHit:
    """Regression for bug_002: cache hits must not deepcopy args."""

    async def test_step_with_non_deepcopyable_arg_replays(self):
        import threading

        @step
        async def takes_lock(lock: threading.Lock, n: int) -> int:
            return n + 1

        @built_workflow
        async def wf(x: int) -> int:
            lock = threading.Lock()
            return await takes_lock(lock, x)

        # First run — must succeed despite threading.Lock not being deepcopyable
        # (deepcopy now wrapped in try/except, falls back to live reference for
        # the invocation_data event only).
        r1 = await wf.run(5)
        assert r1.get_outputs() == [6]


class TestStepDiscoveryAttributeAccess:
    """Regression for bug_008: checkpoint hash must differ when function body changes."""

    async def test_signature_hash_changes_when_function_body_changes(self):
        @built_workflow
        async def wf_a(x: int) -> int:
            return x + 1

        @built_workflow(name="wf_b")
        async def wf_b(x: int) -> int:
            return x * 100

        # Two different function bodies -> different hashes even though the
        # static step-name scan would produce the same empty list.
        assert wf_a.graph_signature_hash != wf_b.graph_signature_hash


class TestAsAgentSignatureParity:
    """Regression for bug_015: as_agent signature must accept description/context_providers."""

    async def test_as_agent_accepts_description_override(self):
        @built_workflow(description="workflow level")
        async def wf(x: str) -> str:
            return x.upper()

        agent = wf.as_agent(name="a", description="agent level")
        assert agent.description == "agent level"

    async def test_as_agent_accepts_context_providers_kwarg(self):
        @built_workflow
        async def wf(x: str) -> str:
            return x

        providers = [object()]  # opaque placeholder; must be stored without error
        agent = wf.as_agent(context_providers=providers)
        assert list(agent.context_providers or []) == providers

    async def test_as_agent_description_defaults_to_workflow_description(self):
        @built_workflow(description="from workflow")
        async def wf(x: str) -> str:
            return x

        agent = wf.as_agent()
        assert agent.description == "from workflow"


class TestFunctionalWorkflowAgentHITL:
    """Regression for bug_013: .as_agent() must surface request_info events."""

    async def test_request_info_surfaces_as_function_approval_request(self):
        @built_workflow
        async def wf(x: str, ctx: RunContext) -> str:
            answer = await ctx.request_info({"need": x}, response_type=str, request_id="rid-1")
            return f"got:{answer}"

        agent = wf.as_agent()
        response = await agent.run("topic")

        # Agent must expose the pending request_id.
        assert "rid-1" in agent.pending_requests

        # Response must contain at least one content item whose type is
        # function_approval_request (or equivalent).
        approval_found = False
        for message in response.messages:
            for content in message.contents:
                if getattr(content, "type", None) == "function_approval_request":
                    approval_found = True
                    break
        assert approval_found, "expected FunctionApprovalRequestContent in agent response"

    async def test_request_info_dataclass_arguments_are_serialized_for_agent(self):
        @dataclass
        class HandoffRequest:
            target_agent: str
            reason: str

        @built_workflow
        async def wf(x: str, ctx: RunContext) -> str:
            answer = await ctx.request_info(
                HandoffRequest(target_agent=x, reason="overflow"),
                response_type=str,
                request_id="rid-1",
            )
            return f"got:{answer}"

        agent = wf.as_agent()
        response = await agent.run("helper")

        function_call_arguments = None
        for message in response.messages:
            for content in message.contents:
                if getattr(content, "type", None) == "function_approval_request" and content.function_call is not None:
                    function_call_arguments = content.function_call.arguments
                    break

        assert function_call_arguments == {
            "request_id": "rid-1",
            "data": {"target_agent": "helper", "reason": "overflow"},
        }
        assert json.loads(json.dumps(function_call_arguments)) == function_call_arguments

    async def test_resume_via_agent_responses_kwarg(self):
        @built_workflow
        async def wf(x: str, ctx: RunContext) -> str:
            answer = await ctx.request_info(x, response_type=str, request_id="rid-1")
            return f"got:{answer}"

        agent = wf.as_agent()
        # First phase: suspend
        await agent.run("topic")
        # Second phase: resume via the agent surface
        response = await agent.run(responses={"rid-1": "answered"})
        # Agent's final response should contain the workflow's text output.
        text_blobs: list[str] = []
        for message in response.messages:
            for content in message.contents:
                text = getattr(content, "text", None)
                if text:
                    text_blobs.append(text)
        assert any("got:answered" in t for t in text_blobs)


class TestRunDocstringAllowsResponsesAndCheckpoint:
    """Regression for bug_010: docstring must permit responses+checkpoint_id combo."""

    def test_docstring_says_at_least_one(self):
        doc = FunctionalWorkflow.run.__doc__ or ""
        assert "At least one" in doc or "at least one" in doc
        assert "Exactly one" not in doc


class TestFunctionalWorkflowExperimentalStage:
    """Tests for the experimental stage annotations applied to functional workflow APIs."""

    def test_public_symbols_are_marked_experimental(self) -> None:
        symbols = [
            get_run_context,
            RunContext,
            StepWrapper,
            step,
            FunctionalWorkflow,
            FunctionalWorkflowDefinition,
            workflow,
            FunctionalWorkflowAgent,
        ]

        for symbol in symbols:
            assert symbol.__feature_stage__ == "experimental"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            assert symbol.__feature_id__ == ExperimentalFeature.FUNCTIONAL_WORKFLOWS.value  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            assert symbol.__doc__ is not None
            assert ".. warning:: Experimental" in symbol.__doc__
