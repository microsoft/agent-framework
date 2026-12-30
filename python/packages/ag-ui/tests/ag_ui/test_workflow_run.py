# Copyright (c) Microsoft. All rights reserved.

"""Tests for native workflow AG-UI runner."""

import json
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass, make_dataclass
from enum import Enum
from types import SimpleNamespace
from typing import Any, cast

import pytest
from ag_ui.core import (
    ActivitySnapshotEvent,
    EventType,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateSnapshotEvent,
)
from agent_framework import (
    Agent,
    AgentContext,
    AgentResponse,
    AgentResponseUpdate,
    ChatResponseUpdate,
    Content,
    Executor,
    InMemoryCheckpointStorage,
    Message,
    WorkflowBuilder,
    WorkflowContext,
    WorkflowErrorDetails,
    WorkflowEvent,
    executor,
    handler,
    response_handler,
    tool,
)
from agent_framework.orchestrations import MagenticPlanReviewResponse
from conftest import StreamingChatClientStub  # pyrefly: ignore[missing-import] # pyright: ignore[reportMissingImports]
from pydantic import BaseModel

from agent_framework_ag_ui._workflow_run import (
    _as_reasoning_content,
    _coerce_content,
    _coerce_json_value,
    _coerce_message,
    _coerce_message_content,
    _coerce_response_for_request,
    _coerce_responses_for_pending_requests,
    _coerce_responses_for_pending_requests_strict,
    _custom_event_value,
    _details_code,
    _details_message,
    _extract_responses_from_messages,
    _interrupt_entry_for_request_event,
    _latest_assistant_contents,
    _latest_user_text,
    _message_role_value,
    _pending_request_events,
    _request_payload_from_request_event,
    _single_pending_response_from_value,
    _text_from_contents,
    _workflow_interrupt_event_value,
    _workflow_payload_to_contents,
    run_workflow_stream,
)


class ProgressEvent(WorkflowEvent):
    """Custom workflow event used to validate CUSTOM mapping."""

    def __init__(self, progress: int) -> None:
        super().__init__(cast(Any, "custom_progress"), data={"progress": progress})


def _run_finished_dump(event: Any) -> dict[str, Any]:
    """Serialize a RUN_FINISHED event as AG-UI wire JSON."""
    return cast(dict[str, Any], event.model_dump(by_alias=True, exclude_none=True))


def _interrupts_from_run_finished(event: Any) -> list[dict[str, Any]]:
    """Return canonical interrupts from a RUN_FINISHED event."""
    dumped = _run_finished_dump(event)
    assert "interrupt" not in dumped
    outcome = dumped.get("outcome")
    assert isinstance(outcome, dict)
    assert outcome.get("type") == "interrupt"
    interrupts = outcome.get("interrupts")
    assert isinstance(interrupts, list)
    return cast(list[dict[str, Any]], interrupts)


def _interrupt_metadata_value(interrupt: dict[str, Any]) -> dict[str, Any]:
    """Return Agent Framework legacy interruption details from canonical metadata."""
    metadata = interrupt.get("metadata")
    assert isinstance(metadata, dict)
    agent_framework_metadata = metadata.get("agent_framework")
    assert isinstance(agent_framework_metadata, dict)
    value = agent_framework_metadata.get("value")
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def test_attach_checkpoint_id_to_interrupts_setdefault() -> None:
    """Issue #8150: attach pause checkpoint_id without overwriting an existing one."""
    from agent_framework_ag_ui._workflow_run import _attach_checkpoint_id_to_interrupts

    empty = _attach_checkpoint_id_to_interrupts([{"id": "r1"}], None)
    assert empty == [{"id": "r1"}]

    attached = _attach_checkpoint_id_to_interrupts(
        [{"id": "r1", "metadata": {"agent_framework": {"type": "workflow_request_info"}}}],
        "cp-123",
    )
    assert attached[0]["metadata"]["agent_framework"]["checkpoint_id"] == "cp-123"
    assert attached[0]["metadata"]["agent_framework"]["type"] == "workflow_request_info"

    preserved = _attach_checkpoint_id_to_interrupts(attached, "cp-other")
    assert preserved[0]["metadata"]["agent_framework"]["checkpoint_id"] == "cp-123"


@pytest.mark.asyncio
async def test_pause_checkpoint_id_ignores_competing_shared_latest() -> None:
    """Prefer this runner's pause checkpoint over a newer shared get_latest() winner."""
    from agent_framework import WorkflowCheckpoint

    from agent_framework_ag_ui._run_common import _build_run_finished_event
    from agent_framework_ag_ui._workflow_run import (
        _interrupts_with_pause_checkpoint,
        _pause_checkpoint_id_for_interrupts,
    )

    class ApprovalExecutor(Executor):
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

    storage = InMemoryCheckpointStorage()
    workflow = WorkflowBuilder(start_executor=ApprovalExecutor(), checkpoint_storage=storage).build()
    first_events = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]},
            workflow,
            checkpoint_storage=storage,
        )
    ]
    first_finished = [event for event in first_events if event.type == "RUN_FINISHED"][0]
    interrupt_payload = _interrupts_from_run_finished(first_finished)
    pause_id = interrupt_payload[0]["metadata"]["agent_framework"]["checkpoint_id"]

    # Inject a newer shared checkpoint that does not cover this interrupt (other owner / stale).
    competing = WorkflowCheckpoint(
        workflow_name=workflow.name,
        graph_signature_hash="competing",
        pending_request_info_events={},
        timestamp="9999-01-01T00:00:00+00:00",
    )
    await storage.save(competing)
    latest = await storage.get_latest(workflow_name=workflow.name)
    assert latest is not None
    assert latest.checkpoint_id == competing.checkpoint_id

    # Workflow-owned baseline from the pause run should already allow advertising pause_id.
    resolved = await _pause_checkpoint_id_for_interrupts(
        workflow=workflow,
        checkpoint_storage=storage,
        interrupts=interrupt_payload,
    )
    assert resolved == pause_id

    rebuilt = _build_run_finished_event(
        "run-1",
        "thread-1",
        interrupts=await _interrupts_with_pause_checkpoint(
            interrupts=interrupt_payload,
            workflow=workflow,
            checkpoint_storage=storage,
        ),
    )
    rebuilt_interrupts = _interrupts_from_run_finished(rebuilt)
    assert rebuilt_interrupts[0]["metadata"]["agent_framework"]["checkpoint_id"] == pause_id


@pytest.mark.asyncio
async def test_builder_checkpoint_storage_attaches_id_without_run_arg() -> None:
    """WorkflowBuilder(checkpoint_storage=...) alone must still advertise pause checkpoint_id."""

    class ApprovalExecutor(Executor):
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

    storage = InMemoryCheckpointStorage()
    workflow = WorkflowBuilder(start_executor=ApprovalExecutor(), checkpoint_storage=storage).build()
    # Deliberately omit checkpoint_storage= on the AG-UI entrypoint (builder path only).
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]
    finished = [event for event in events if event.type == "RUN_FINISHED"][0]
    interrupt_payload = _interrupts_from_run_finished(finished)
    checkpoints = await storage.list_checkpoints(workflow_name=workflow.name)
    assert checkpoints
    assert interrupt_payload[0]["metadata"]["agent_framework"]["checkpoint_id"] == checkpoints[-1].checkpoint_id


@pytest.mark.asyncio
async def test_builder_checkpoint_storage_resume_round_trips_without_agui_storage() -> None:
    """Pause IDs from builder storage must resume with resume payload even without AG-UI storage."""

    class ApprovalExecutor(Executor):
        def __init__(self) -> None:
            super().__init__(id="approval_executor")

        @handler
        async def start(self, message: Any, ctx: WorkflowContext) -> None:
            del message
            await ctx.request_info("need-input", str, request_id="req-1")

        @response_handler
        async def handle(self, original_request: str, response: str, ctx: WorkflowContext) -> None:
            del original_request
            await ctx.yield_output(f"got:{response}")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    storage = InMemoryCheckpointStorage()
    workflow = WorkflowBuilder(start_executor=ApprovalExecutor(), checkpoint_storage=storage).build()

    pause_events = [
        event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)
    ]
    finished = [event for event in pause_events if event.type == "RUN_FINISHED"][0]
    pause_id = _interrupts_from_run_finished(finished)[0]["metadata"]["agent_framework"]["checkpoint_id"]

    # Cold resume: omit AG-UI checkpoint_storage; rely on builder storage only.
    resume_events = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [],
                "resume": {"interrupts": [{"id": "req-1", "value": "ok"}]},
                "forwarded_props": {"checkpoint_id": pause_id},
            },
            workflow,
        )
    ]
    assert "RUN_ERROR" not in [event.type for event in resume_events]
    assert "RUN_FINISHED" in [event.type for event in resume_events]
    text = "".join(getattr(event, "delta", "") for event in resume_events if event.type == "TEXT_MESSAGE_CONTENT")
    assert "got:ok" in text


@pytest.mark.asyncio
async def test_resolve_pause_checkpoint_id_is_run_scoped_without_storage() -> None:
    """Stale runner ids must not be advertised when baseline shows this run did not persist."""

    class ApprovalExecutor(Executor):
        def __init__(self) -> None:
            super().__init__(id="approval_executor")

        @handler
        async def start(self, message: Any, ctx: WorkflowContext) -> None:
            del message
            await ctx.request_info("need-input", str, request_id="req-1")

        @response_handler
        async def handle(self, original_request: str, response: str, ctx: WorkflowContext) -> None:
            del original_request, response
            await ctx.yield_output("done")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    workflow = WorkflowBuilder(start_executor=ApprovalExecutor()).build()
    # Simulate a leftover id from a prior run on a workflow with no checkpoint storage.
    workflow._runner._previous_checkpoint_id = "stale-from-prior-run"  # pyright: ignore[reportPrivateUsage]

    from agent_framework_ag_ui._workflow_run import _pause_checkpoint_id_for_interrupts

    interrupts = [{"id": "req-1", "value": "need-input"}]
    workflow._run_baseline_checkpoint_id = "stale-from-prior-run"  # pyright: ignore[reportPrivateUsage]
    assert (
        await _pause_checkpoint_id_for_interrupts(
            workflow=workflow,
            checkpoint_storage=None,
            interrupts=interrupts,
        )
        is None
    )
    assert (
        await _pause_checkpoint_id_for_interrupts(
            workflow=workflow,
            checkpoint_storage=None,
            interrupts=interrupts,
            baseline_checkpoint_id=None,
        )
        == "stale-from-prior-run"
    )


async def test_workflow_run_maps_custom_and_text_events():
    """Custom workflow events and yielded text are mapped to AG-UI events."""

    @executor(id="start")
    async def start(message: Any, ctx: WorkflowContext[Any, str]) -> None:
        await ctx.add_event(ProgressEvent(10))
        await ctx.yield_output("Hello workflow")

    workflow = WorkflowBuilder(start_executor=start).build()
    input_data = {"messages": [{"role": "user", "content": "go"}]}

    events = [event async for event in run_workflow_stream(input_data, workflow)]

    event_types = [event.type for event in events]
    assert "RUN_STARTED" in event_types
    assert "CUSTOM" in event_types
    assert "TEXT_MESSAGE_CONTENT" in event_types
    assert "STEP_STARTED" in event_types
    assert "STEP_FINISHED" in event_types
    assert "RUN_FINISHED" in event_types

    custom_events = [event for event in events if event.type == "CUSTOM" and event.name == "custom_progress"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert len(custom_events) == 1
    assert custom_events[0].value == {"progress": 10}  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


async def test_workflow_run_maps_intermediate_text_to_reasoning_events():
    """Intermediate workflow output is surfaced as AG-UI reasoning, not a generic CustomEvent."""

    @executor(id="thinker")
    async def thinker(message: Any, ctx: WorkflowContext[str, str]) -> None:
        # Intermediate-designated executor: text should render as reasoning.
        await ctx.yield_output("Analyzing the problem...")
        await ctx.send_message("go")

    @executor(id="finalizer")
    async def finalizer(message: str, ctx: WorkflowContext[None, str]) -> None:
        # Output-designated executor: final assistant text.
        await ctx.yield_output("Here's my answer!")

    workflow = (
        WorkflowBuilder(
            start_executor=thinker,
            output_from=[finalizer],
            intermediate_output_from=[thinker],
        )
        .add_edge(thinker, finalizer)
        .build()
    )
    input_data = {"messages": [{"role": "user", "content": "solve it"}]}

    events = [event async for event in run_workflow_stream(input_data, workflow)]
    event_types = [event.type for event in events]

    # The intermediate text renders as reasoning ...
    assert "REASONING_MESSAGE_CONTENT" in event_types
    reasoning_deltas = [event.delta for event in events if event.type == "REASONING_MESSAGE_CONTENT"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert "Analyzing the problem..." in reasoning_deltas

    # ... and is not swallowed by the generic custom-event fallback.
    assert not [event for event in events if event.type == "CUSTOM" and event.name == "intermediate"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    # The final output still renders as an assistant text message.
    assert "TEXT_MESSAGE_CONTENT" in event_types
    text_deltas = [event.delta for event in events if event.type == "TEXT_MESSAGE_CONTENT"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert "Here's my answer!" in text_deltas


async def test_workflow_run_maps_data_alias_text_to_reasoning_events():
    """The deprecated ``type='data'`` alias is treated like ``intermediate`` and renders as reasoning."""

    @executor(id="emitter")
    async def emitter(message: Any, ctx: WorkflowContext[Any, str]) -> None:
        # Deprecated compatibility alias for an intermediate emission.
        await ctx.add_event(WorkflowEvent.emit("emitter", "legacy reasoning"))
        await ctx.yield_output("final answer")

    workflow = WorkflowBuilder(start_executor=emitter).build()
    input_data = {"messages": [{"role": "user", "content": "go"}]}

    with pytest.warns(DeprecationWarning):
        events = [event async for event in run_workflow_stream(input_data, workflow)]

    reasoning_deltas = [event.delta for event in events if event.type == "REASONING_MESSAGE_CONTENT"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert "legacy reasoning" in reasoning_deltas
    assert not [event for event in events if event.type == "CUSTOM" and event.name == "data"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    # The genuine output is still emitted as an assistant text message.
    text_deltas = [event.delta for event in events if event.type == "TEXT_MESSAGE_CONTENT"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert "final answer" in text_deltas


def test_as_reasoning_content_preserves_protected_data():
    """Re-tagging text as reasoning keeps encrypted protected_data and passes non-text through."""
    text = Content("text", text="thinking", protected_data="enc-blob")

    reasoning = _as_reasoning_content(text)

    assert reasoning.type == "text_reasoning"
    assert reasoning.text == "thinking"
    # Without this the ReasoningEncryptedValueEvent and snapshot encryptedValue are lost.
    assert reasoning.protected_data == "enc-blob"

    # Non-text content (e.g. a tool call) is returned unchanged.
    call = Content.from_function_call(call_id="c1", name="tool", arguments="{}")
    assert _as_reasoning_content(call) is call


async def test_workflow_run_closes_reasoning_before_run_finished():
    """Intermediate reasoning with no terminal text still closes before the terminal event."""

    @executor(id="thinker")
    async def thinker(message: Any, ctx: WorkflowContext[Any, str]) -> None:
        # Intermediate output only -- no terminal assistant text follows.
        await ctx.yield_output("Thinking, but no final answer...")

    workflow = WorkflowBuilder(
        start_executor=thinker,
        output_from=[],
        intermediate_output_from=[thinker],
    ).build()
    input_data = {"messages": [{"role": "user", "content": "go"}]}

    events = [event async for event in run_workflow_stream(input_data, workflow)]
    event_types = [event.type for event in events]

    assert "REASONING_END" in event_types
    assert "RUN_FINISHED" in event_types
    run_finished_idx = next(i for i, event in enumerate(events) if event.type == "RUN_FINISHED")
    # Every reasoning event -- including the closing REASONING_MESSAGE_END / REASONING_END --
    # must precede RUN_FINISHED so clients that stop at the terminal event get a complete stream.
    reasoning_idxs = [i for i, event in enumerate(events) if "REASONING" in str(event.type)]
    assert reasoning_idxs
    assert max(reasoning_idxs) < run_finished_idx


async def test_workflow_run_closes_reasoning_before_request_info():
    """An open reasoning block is closed before a request_info tool call (not left spanning it)."""

    @executor(id="asker")
    async def asker(message: Any, ctx: WorkflowContext[Any, str]) -> None:
        # Intermediate reasoning, then a human-in-the-loop request in the same run.
        await ctx.yield_output("Thinking before I ask...")
        await ctx.request_info("Need approval", str, request_id="approval-1")

    workflow = WorkflowBuilder(
        start_executor=asker,
        output_from=[],
        intermediate_output_from=[asker],
    ).build()
    input_data = {"messages": [{"role": "user", "content": "go"}]}

    events = [event async for event in run_workflow_stream(input_data, workflow)]
    event_types = [event.type for event in events]

    assert "REASONING_END" in event_types
    reasoning_end_idx = max(i for i, event in enumerate(events) if "REASONING" in str(event.type))
    request_start_idx = next(
        i
        for i, event in enumerate(events)
        if event.type == "TOOL_CALL_START" and getattr(event, "tool_call_id", None) == "approval-1"
    )
    # The reasoning block must be fully closed before the request_info tool call.
    assert reasoning_end_idx < request_start_idx


async def test_workflow_run_roleless_intermediate_update_becomes_reasoning():
    """A role-less AgentResponseUpdate on the intermediate path surfaces its text as reasoning."""

    @executor(id="thinker")
    async def thinker(message: Any, ctx: WorkflowContext[str, Any]) -> None:
        # role=None is the common shape for streamed continuation chunks.
        await ctx.yield_output(AgentResponseUpdate(contents=[Content.from_text("Role-less thought")], role=None))
        await ctx.send_message("go")

    @executor(id="finalizer")
    async def finalizer(message: str, ctx: WorkflowContext[None, str]) -> None:
        await ctx.yield_output("Done.")

    workflow = (
        WorkflowBuilder(
            start_executor=thinker,
            output_from=[finalizer],
            intermediate_output_from=[thinker],
        )
        .add_edge(thinker, finalizer)
        .build()
    )
    input_data = {"messages": [{"role": "user", "content": "go"}]}

    events = [event async for event in run_workflow_stream(input_data, workflow)]

    reasoning_deltas = [event.delta for event in events if event.type == "REASONING_MESSAGE_CONTENT"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert "Role-less thought" in reasoning_deltas
    # The role-less text must not be dropped into a generic custom event.
    assert not [event for event in events if event.type == "CUSTOM" and event.name == "workflow_output"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


@pytest.mark.parametrize("workflow_name", [None, "customer_support_pipeline"])
async def test_workflow_and_agent_spans_use_supplied_agui_thread_id(
    monkeypatch: pytest.MonkeyPatch, workflow_name: str | None
) -> None:
    """Workflow spans use supplied AG-UI threads without replacing provider fallback behavior."""
    import agent_framework.observability as observability
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        observability,
        "OBSERVABILITY_SETTINGS",
        SimpleNamespace(
            ENABLED=True,
            SENSITIVE_DATA_ENABLED=False,
            use_latest_experimental_gen_ai_semconv=True,
        ),
    )
    monkeypatch.setattr(observability, "get_tracer", lambda *args, **kwargs: tracer_provider.get_tracer("test"))

    call_count = 0

    async def scripted_stream(
        messages: Any,
        options: Any,
        **kwargs: Any,
    ) -> AsyncIterator[ChatResponseUpdate]:
        nonlocal call_count
        del messages, options, kwargs
        call_count += 1
        yield ChatResponseUpdate(
            contents=[Content.from_text(text=f"Reply {call_count}")],
            conversation_id="provider-conversation",
        )

    async def passthrough_middleware(_context: AgentContext, call_next: Any) -> None:
        await call_next()

    participant = Agent(
        client=StreamingChatClientStub(scripted_stream),
        name="workflow-agent",
        middleware=[passthrough_middleware],
    )
    workflow = WorkflowBuilder(start_executor=participant, output_from="all", name=workflow_name).build()

    for run_number in (1, 2):
        events = [
            event
            async for event in run_workflow_stream(
                {
                    "thread_id": "ag-ui-workflow-thread",
                    "run_id": f"run-{run_number}",
                    "messages": [{"role": "user", "content": f"Turn {run_number}"}],
                },
                workflow,
            )
        ]
        run_started = next(event for event in events if isinstance(event, RunStartedEvent))
        run_finished = next(event for event in events if isinstance(event, RunFinishedEvent))
        assert (run_started.thread_id, run_started.run_id) == (
            "ag-ui-workflow-thread",
            f"run-{run_number}",
        )
        assert (run_finished.thread_id, run_finished.run_id) == (
            "ag-ui-workflow-thread",
            f"run-{run_number}",
        )

    spans_by_operation: dict[str, list[Any]] = {"invoke_agent": [], "chat": []}
    for span in exporter.get_finished_spans():
        if span.attributes is None:
            continue
        operation = span.attributes.get("gen_ai.operation.name")
        if isinstance(operation, str) and operation in spans_by_operation:
            spans_by_operation[operation].append(span)

    for spans in spans_by_operation.values():
        assert len(spans) == 2
        assert [span.attributes.get("gen_ai.conversation.id") for span in spans if span.attributes is not None] == [
            "ag-ui-workflow-thread",
            "ag-ui-workflow-thread",
        ]

    expected_span_name = f"invoke_workflow {workflow_name}" if workflow_name else "invoke_workflow"
    workflow_spans = [span for span in exporter.get_finished_spans() if span.name == expected_span_name]
    assert len(workflow_spans) == 2
    workflow_conversation_ids = []
    for span in workflow_spans:
        assert span.attributes is not None
        if workflow_name:
            assert span.attributes["gen_ai.workflow.name"] == workflow_name
        else:
            assert "gen_ai.workflow.name" not in span.attributes
        workflow_conversation_ids.append(span.attributes.get("gen_ai.conversation.id"))

    assert workflow_conversation_ids == [
        "ag-ui-workflow-thread",
        "ag-ui-workflow-thread",
    ]

    exporter.clear()
    events = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "Provider fallback"}]},
            workflow,
        )
    ]
    assert any(isinstance(event, RunFinishedEvent) for event in events)

    fallback_agent_span = next(
        span
        for span in exporter.get_finished_spans()
        if span.attributes is not None and span.attributes.get("gen_ai.operation.name") == "invoke_agent"
    )
    assert fallback_agent_span.attributes is not None
    assert fallback_agent_span.attributes.get("gen_ai.conversation.id") == "provider-conversation"

    fallback_workflow_span = next(span for span in exporter.get_finished_spans() if span.name == expected_span_name)
    assert fallback_workflow_span.attributes is not None
    assert "gen_ai.conversation.id" not in fallback_workflow_span.attributes


async def test_workflow_run_request_info_emits_interrupt_and_resume_works():
    """request_info should emit interrupt metadata and resume should continue run."""

    @executor(id="requester")
    async def requester(message: Any, ctx: WorkflowContext) -> None:
        await ctx.request_info("Need approval", str)

    workflow = WorkflowBuilder(start_executor=requester).build()

    first_run_events: list[Any] = [
        event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)
    ]

    run_finished_events = [event for event in first_run_events if event.type == "RUN_FINISHED"]
    assert len(run_finished_events) == 1
    interrupt_payload = _interrupts_from_run_finished(run_finished_events[0])
    assert len(interrupt_payload) == 1

    request_id = str(interrupt_payload[0]["id"])
    assert request_id

    resumed_events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {"messages": [], "resume": {"interrupts": [{"id": request_id, "value": "approved"}]}},
            workflow,
        )
    ]

    resumed_types = [event.type for event in resumed_events]
    assert "RUN_STARTED" in resumed_types
    assert "RUN_FINISHED" in resumed_types
    assert "RUN_ERROR" not in resumed_types


async def test_workflow_run_request_info_closes_open_text_message() -> None:
    """Text output should end before request_info interrupt events begin."""

    @executor(id="requester")
    async def requester(message: Any, ctx: WorkflowContext) -> None:
        del message
        await ctx.yield_output("Please confirm this action.")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        await ctx.request_info("Need approval", str, request_id="approval-1")

    workflow = WorkflowBuilder(start_executor=requester).build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    content_index = next(i for i, event in enumerate(events) if event.type == "TEXT_MESSAGE_CONTENT")
    end_index = next(i for i, event in enumerate(events) if event.type == "TEXT_MESSAGE_END")
    request_start_index = next(
        i
        for i, event in enumerate(events)
        if event.type == "TOOL_CALL_START" and getattr(event, "tool_call_id", None) == "approval-1"
    )

    assert content_index < end_index < request_start_index


async def test_workflow_run_approval_pause_closes_open_real_tool_call() -> None:
    """Streamed function calls must receive TOOL_CALL_END before approval interrupt.

    Regression for microsoft/agent-framework#8244: Workflow AG-UI clients reject
    RUN_FINISHED while a real tool call id is still open after request_info.
    """

    @executor(id="approval_with_streamed_tool")
    async def approval_with_streamed_tool(message: Any, ctx: WorkflowContext[Any, AgentResponseUpdate]) -> None:
        del message
        function_call = Content.from_function_call(
            call_id="weather-call",
            name="api_getWeather",
            arguments={"city": "Seattle"},
        )
        await ctx.yield_output(AgentResponseUpdate(contents=[function_call], role=None))
        approval_request = Content.from_function_approval_request(id="approval-1", function_call=function_call)
        await ctx.request_info(approval_request, Content, request_id="approval-1")

    workflow = WorkflowBuilder(start_executor=approval_with_streamed_tool).build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    real_tool_start_index = next(
        i
        for i, event in enumerate(events)
        if event.type == "TOOL_CALL_START" and getattr(event, "tool_call_id", None) == "weather-call"
    )
    real_tool_end_index = next(
        i
        for i, event in enumerate(events)
        if event.type == "TOOL_CALL_END" and getattr(event, "tool_call_id", None) == "weather-call"
    )
    request_info_start_index = next(
        i
        for i, event in enumerate(events)
        if event.type == "TOOL_CALL_START"
        and getattr(event, "tool_call_name", None) == "request_info"
        and getattr(event, "tool_call_id", None) == "approval-1"
    )
    request_info_end_index = next(
        i
        for i, event in enumerate(events)
        if event.type == "TOOL_CALL_END" and getattr(event, "tool_call_id", None) == "approval-1"
    )
    run_finished_index = next(i for i, event in enumerate(events) if event.type == "RUN_FINISHED")

    assert real_tool_start_index < real_tool_end_index
    assert real_tool_end_index < request_info_start_index
    assert request_info_start_index < request_info_end_index < run_finished_index

    open_tool_ids: set[str] = set()
    for event in events[: run_finished_index + 1]:
        tool_call_id = getattr(event, "tool_call_id", None)
        if not isinstance(tool_call_id, str):
            continue
        if event.type == "TOOL_CALL_START":
            open_tool_ids.add(tool_call_id)
        elif event.type == "TOOL_CALL_END":
            open_tool_ids.discard(tool_call_id)
    assert open_tool_ids == set(), f"Tool calls still open at RUN_FINISHED: {sorted(open_tool_ids)}"

    finished = events[run_finished_index]
    interrupts = _interrupts_from_run_finished(finished)
    assert interrupts[0]["id"] == "approval-1"


async def test_workflow_run_approval_resume_skips_unmatched_tool_call_end() -> None:
    """After synthetic close, resume must not re-END the original tool call id.

    Regression for PR review on #8373 / #8244: a fresh FlowState on resume would
    otherwise emit TOOL_CALL_END via _emit_tool_result_common without a matching
    TOOL_CALL_START in that run. Match Agent approval resume (RESULT only).
    """

    class ApprovalWithStreamedTool(Executor):
        def __init__(self) -> None:
            super().__init__(id="approval_with_streamed_tool")

        @handler
        async def start(self, message: Any, ctx: WorkflowContext[Any, AgentResponseUpdate]) -> None:
            del message
            function_call = Content.from_function_call(
                call_id="weather-call",
                name="api_getWeather",
                arguments={"city": "Seattle"},
            )
            await ctx.yield_output(AgentResponseUpdate(contents=[function_call], role=None))
            approval_request = Content.from_function_approval_request(id="approval-1", function_call=function_call)
            await ctx.request_info(approval_request, Content, request_id="approval-1")

        @response_handler
        async def handle_approval(
            self, original_request: Content, response: Content, ctx: WorkflowContext[Any, AgentResponseUpdate | str]
        ) -> None:
            del original_request
            call_id = "weather-call"
            if bool(response.approved):
                await ctx.yield_output(
                    AgentResponseUpdate(
                        contents=[Content.from_function_result(call_id=call_id, result="Sunny in Seattle")],
                        role="tool",
                    )
                )
                await ctx.yield_output("Weather tool approved.")
            else:
                await ctx.yield_output("Weather tool rejected.")

    workflow = WorkflowBuilder(start_executor=ApprovalWithStreamedTool()).build()
    first_events = [
        event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)
    ]
    first_finished = [event for event in first_events if event.type == "RUN_FINISHED"][0]
    interrupt_payload = _interrupts_from_run_finished(first_finished)
    interrupt_value = _interrupt_metadata_value(interrupt_payload[0])

    # Interrupt turn must close the real tool id before RUN_FINISHED.
    assert any(
        event.type == "TOOL_CALL_END" and getattr(event, "tool_call_id", None) == "weather-call"
        for event in first_events
    )

    resumed_events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [],
                "resume": [
                    {
                        "interruptId": "approval-1",
                        "status": "resolved",
                        "payload": {
                            "type": "function_approval_response",
                            "approved": True,
                            "id": "approval-1",
                            "function_call": interrupt_value.get("function_call"),
                        },
                    }
                ],
            },
            workflow,
        )
    ]

    assert "RUN_ERROR" not in [event.type for event in resumed_events]
    assert not any(
        event.type in {"TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END"}
        and getattr(event, "tool_call_id", None) == "weather-call"
        for event in resumed_events
    ), "Resume must not re-open or re-end the synthetically closed tool call id"
    result_events = [
        event
        for event in resumed_events
        if event.type == "TOOL_CALL_RESULT" and getattr(event, "tool_call_id", None) == "weather-call"
    ]
    assert len(result_events) == 1
    assert "Sunny" in result_events[0].content  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


async def test_workflow_run_request_info_interrupt_uses_raw_dict_value():
    """Dict request payloads should be preserved in canonical interrupt metadata."""

    @executor(id="requester")
    async def requester(message: Any, ctx: WorkflowContext) -> None:
        await ctx.request_info(
            {
                "message": "Choose a flight",
                "options": [{"airline": "KLM"}],
                "recommendation": {"airline": "KLM"},
                "agent": "flights",
            },
            dict,
            request_id="flights-choice",
        )

    workflow = WorkflowBuilder(start_executor=requester).build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    run_finished = [event for event in events if event.type == "RUN_FINISHED"][0]
    interrupt_payload = _interrupts_from_run_finished(run_finished)
    interrupt_value = _interrupt_metadata_value(interrupt_payload[0])
    assert interrupt_payload[0]["id"] == "flights-choice"
    assert interrupt_payload[0]["reason"] == "input_required"
    assert interrupt_payload[0]["message"] == "Choose a flight"
    assert interrupt_value["agent"] == "flights"
    assert interrupt_value["message"] == "Choose a flight"


async def test_workflow_run_resume_from_forwarded_command_payload() -> None:
    """forwarded_props.command.resume should support canonical resume entries."""

    @executor(id="requester")
    async def requester(message: Any, ctx: WorkflowContext) -> None:
        del message
        await ctx.request_info({"options": [{"airline": "KLM"}]}, dict, request_id="flights-choice")

    workflow = WorkflowBuilder(start_executor=requester).build()
    _ = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    resumed_events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [],
                "forwarded_props": {
                    "command": {
                        "resume": [
                            {
                                "interruptId": "flights-choice",
                                "status": "resolved",
                                "payload": {"airline": "KLM", "departure": "AMS", "arrival": "SFO"},
                            }
                        ]
                    }
                },
            },
            workflow,
        )
    ]

    resumed_types = [event.type for event in resumed_events]
    assert "RUN_ERROR" not in resumed_types
    finished = [event for event in resumed_events if event.type == "RUN_FINISHED"][0].model_dump()
    assert "interrupt" not in finished


async def test_workflow_run_structured_user_json_with_pending_request_emits_run_error() -> None:
    """A pending request requires canonical resume entries, not heuristic JSON user replies."""

    @executor(id="requester")
    async def requester(message: Any, ctx: WorkflowContext) -> None:
        del message
        await ctx.request_info({"options": [{"name": "Hotel Zoe"}]}, dict, request_id="hotel-choice")

    workflow = WorkflowBuilder(start_executor=requester).build()
    _ = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    resumed_events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [{"role": "user", "content": json.dumps({"name": "Hotel Zoe"})}],
            },
            workflow,
        )
    ]

    resumed_types = [event.type for event in resumed_events]
    assert resumed_types == ["RUN_STARTED", "RUN_ERROR"]
    run_error = [event for event in resumed_events if event.type == "RUN_ERROR"][0]
    assert run_error.code == "WORKFLOW_RESUME_REQUIRED"


async def test_workflow_run_resume_content_response_from_json_payload() -> None:
    """JSON resume payloads should coerce into Content responses for approval requests."""

    class ApprovalExecutor(Executor):
        def __init__(self) -> None:
            super().__init__(id="approval_executor")

        @handler
        async def start(self, message: Any, ctx: WorkflowContext) -> None:
            del message
            function_call = Content.from_function_call(
                call_id="refund-call",
                name="submit_refund",
                arguments={"order_id": "12345", "amount": "$89.99"},
            )
            approval_request = Content.from_function_approval_request(id="approval-1", function_call=function_call)
            await ctx.request_info(approval_request, Content, request_id="approval-1")

        @response_handler
        async def handle_approval(self, original_request: Content, response: Content, ctx: WorkflowContext) -> None:
            del original_request
            status = "approved" if bool(response.approved) else "rejected"
            await ctx.yield_output(f"Refund tool call {status}.")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    workflow = WorkflowBuilder(start_executor=ApprovalExecutor()).build()
    first_events = [
        event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)
    ]
    first_finished = [event for event in first_events if event.type == "RUN_FINISHED"][0]
    interrupt_payload = _interrupts_from_run_finished(first_finished)
    interrupt_value = _interrupt_metadata_value(interrupt_payload[0])

    resumed_events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [],
                "resume": {
                    "interrupts": [
                        {
                            "id": "approval-1",
                            "value": {
                                "type": "function_approval_response",
                                "approved": True,
                                "id": interrupt_value.get("id", "approval-1"),
                                "function_call": interrupt_value.get("function_call"),
                            },
                        }
                    ]
                },
            },
            workflow,
        )
    ]

    resumed_types = [event.type for event in resumed_events]
    assert "RUN_ERROR" not in resumed_types
    assert "TEXT_MESSAGE_CONTENT" in resumed_types
    resumed_finished = [event for event in resumed_events if event.type == "RUN_FINISHED"][0].model_dump()
    assert "interrupt" not in resumed_finished
    text_deltas = [event.delta for event in resumed_events if event.type == "TEXT_MESSAGE_CONTENT"]
    assert any("approved" in delta for delta in text_deltas)


async def test_workflow_run_resume_content_response_after_checkpoint_restore() -> None:
    """A JSON function_approval_response resumes correctly through a cold checkpoint restore.

    Regression test: on a checkpoint restore the pending approval request only reappears
    after the checkpoint is restored, so resume responses must be coerced against the
    post-restore pending set. Without that, the raw JSON payload reaches core uncoerced
    and is rejected with "Response type mismatch ... expected Content, got dict" -- the
    same payload that already resumes cleanly on the non-checkpoint path.
    """

    class ApprovalExecutor(Executor):
        def __init__(self) -> None:
            super().__init__(id="approval_executor")

        @handler
        async def start(self, message: Any, ctx: WorkflowContext) -> None:
            del message
            function_call = Content.from_function_call(
                call_id="refund-call",
                name="submit_refund",
                arguments={"order_id": "12345", "amount": "$89.99"},
            )
            approval_request = Content.from_function_approval_request(id="approval-1", function_call=function_call)
            await ctx.request_info(approval_request, Content, request_id="approval-1")

        @response_handler
        async def handle_approval(self, original_request: Content, response: Content, ctx: WorkflowContext) -> None:
            del original_request
            status = "approved" if bool(response.approved) else "rejected"
            await ctx.yield_output(f"Refund tool call {status}.")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    storage = InMemoryCheckpointStorage()
    workflow = WorkflowBuilder(start_executor=ApprovalExecutor(), checkpoint_storage=storage).build()

    # First run: hit the approval interrupt and let core checkpoint the pending state.
    first_events = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]},
            workflow,
            checkpoint_storage=storage,
        )
    ]
    assert "RUN_ERROR" not in [event.type for event in first_events]
    first_finished = [event for event in first_events if event.type == "RUN_FINISHED"][0]
    interrupt_payload = _interrupts_from_run_finished(first_finished)
    interrupt_value = _interrupt_metadata_value(interrupt_payload[0])

    checkpoints = sorted(
        await storage.list_checkpoints(workflow_name=workflow.name),
        key=lambda checkpoint: checkpoint.timestamp,
    )
    assert checkpoints, "expected the interrupted run to create a checkpoint"
    resume_checkpoint_id = checkpoints[-1].checkpoint_id
    # Issue #8150: interrupt metadata must carry the pause checkpoint for multi-worker resume.
    assert interrupt_payload[0]["metadata"]["agent_framework"]["checkpoint_id"] == resume_checkpoint_id

    # Resume on a FRESH workflow instance so no pending requests exist in memory until
    # the checkpoint is restored -- a cold restore, as after a process restart.
    resumed_workflow = WorkflowBuilder(start_executor=ApprovalExecutor()).build()
    resumed_events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [],
                "resume": {
                    "interrupts": [
                        {
                            "id": "approval-1",
                            "value": {
                                "type": "function_approval_response",
                                "approved": True,
                                "id": interrupt_value.get("id", "approval-1"),
                                "function_call": interrupt_value.get("function_call"),
                            },
                        }
                    ]
                },
            },
            resumed_workflow,
            checkpoint_id=resume_checkpoint_id,
            checkpoint_storage=storage,
        )
    ]

    resumed_types = [event.type for event in resumed_events]
    assert "RUN_ERROR" not in resumed_types
    assert "TEXT_MESSAGE_CONTENT" in resumed_types
    text_deltas = [event.delta for event in resumed_events if event.type == "TEXT_MESSAGE_CONTENT"]
    assert any("approved" in delta for delta in text_deltas)


async def test_workflow_run_resume_restores_checkpoint_exactly_once() -> None:
    """A checkpointed AG-UI resume must restore -- and run on_checkpoint_restore -- once.

    Custom ``on_checkpoint_restore`` hooks are not required to be idempotent. Coercing the
    resume responses against the checkpoint's pending requests must therefore read the
    persisted pending set without a second restore. This asserts the resumed executor's
    restore hook fires exactly once (it would fire twice under a pre-restore-then-run
    approach that hydrates pending requests by restoring the whole checkpoint first).
    """

    class CountingApprovalExecutor(Executor):
        def __init__(self) -> None:
            super().__init__(id="approval_executor")
            self.restore_count = 0

        @handler
        async def start(self, message: Any, ctx: WorkflowContext) -> None:
            del message
            function_call = Content.from_function_call(
                call_id="refund-call",
                name="submit_refund",
                arguments={"order_id": "12345", "amount": "$89.99"},
            )
            approval_request = Content.from_function_approval_request(id="approval-1", function_call=function_call)
            await ctx.request_info(approval_request, Content, request_id="approval-1")

        @response_handler
        async def handle_approval(self, original_request: Content, response: Content, ctx: WorkflowContext) -> None:
            del original_request
            status = "approved" if bool(response.approved) else "rejected"
            await ctx.yield_output(f"Refund tool call {status}.")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

        async def on_checkpoint_restore(self, state: dict[str, Any]) -> None:
            self.restore_count += 1

    storage = InMemoryCheckpointStorage()
    workflow = WorkflowBuilder(start_executor=CountingApprovalExecutor(), checkpoint_storage=storage).build()

    # First run: hit the approval interrupt and let core checkpoint the pending state.
    first_events = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]},
            workflow,
            checkpoint_storage=storage,
        )
    ]
    assert "RUN_ERROR" not in [event.type for event in first_events]
    first_finished = [event for event in first_events if event.type == "RUN_FINISHED"][0]
    interrupt_payload = _interrupts_from_run_finished(first_finished)
    interrupt_value = _interrupt_metadata_value(interrupt_payload[0])

    checkpoints = sorted(
        await storage.list_checkpoints(workflow_name=workflow.name),
        key=lambda checkpoint: checkpoint.timestamp,
    )
    assert checkpoints, "expected the interrupted run to create a checkpoint"
    resume_checkpoint_id = checkpoints[-1].checkpoint_id

    # Resume on a FRESH workflow instance (cold restore, as after a process restart) so the
    # restore hook count starts at zero and reflects only restores performed by this resume.
    resumed_executor = CountingApprovalExecutor()
    resumed_workflow = WorkflowBuilder(start_executor=resumed_executor).build()
    resumed_events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [],
                "resume": {
                    "interrupts": [
                        {
                            "id": "approval-1",
                            "value": {
                                "type": "function_approval_response",
                                "approved": True,
                                "id": interrupt_value.get("id", "approval-1"),
                                "function_call": interrupt_value.get("function_call"),
                            },
                        }
                    ]
                },
            },
            resumed_workflow,
            checkpoint_id=resume_checkpoint_id,
            checkpoint_storage=storage,
        )
    ]

    assert "RUN_ERROR" not in [event.type for event in resumed_events]
    assert resumed_executor.restore_count == 1, (
        f"expected exactly one checkpoint restore per resume, got {resumed_executor.restore_count}"
    )


async def test_workflow_run_resume_message_list_from_json_payload() -> None:
    """Resume payloads should coerce AG-UI message dictionaries into list[Message] responses."""

    class MessageRequestExecutor(Executor):
        def __init__(self) -> None:
            super().__init__(id="message_request_executor")

        @handler
        async def start(self, message: Any, ctx: WorkflowContext) -> None:
            del message
            await ctx.request_info({"prompt": "Need user follow-up"}, list[Message], request_id="handoff-user-input")

        @response_handler
        async def handle_user_input(
            self, original_request: dict, response: list[Message], ctx: WorkflowContext
        ) -> None:
            del original_request
            user_text = response[0].text if response else ""
            await ctx.yield_output(f"Captured response: {user_text}")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    workflow = WorkflowBuilder(start_executor=MessageRequestExecutor()).build()
    _ = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "start"}]}, workflow)]

    resumed_events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [],
                "resume": {
                    "interrupts": [
                        {
                            "id": "handoff-user-input",
                            "value": [
                                {
                                    "role": "user",
                                    "contents": [{"type": "text", "text": "Please ship a replacement instead."}],
                                }
                            ],
                        }
                    ]
                },
            },
            workflow,
        )
    ]

    resumed_types = [event.type for event in resumed_events]
    assert "RUN_ERROR" not in resumed_types
    assert "TEXT_MESSAGE_CONTENT" in resumed_types
    resumed_finished = [event for event in resumed_events if event.type == "RUN_FINISHED"][0].model_dump()
    assert "interrupt" not in resumed_finished
    text_deltas = [event.delta for event in resumed_events if event.type == "TEXT_MESSAGE_CONTENT"]
    assert any("replacement" in delta for delta in text_deltas)


async def test_workflow_run_non_chat_output_maps_to_custom_output_event():
    """Non-chat workflow outputs are emitted as CUSTOM workflow_output events."""

    @executor(id="structured")
    async def structured(message: Any, ctx: WorkflowContext[Any, dict[str, int]]) -> None:
        await ctx.yield_output({"count": 3})

    workflow = WorkflowBuilder(start_executor=structured).build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    output_custom = [event for event in events if event.type == "CUSTOM" and event.name == "workflow_output"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert len(output_custom) == 1
    assert output_custom[0].value == {"count": 3}  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


@pytest.mark.parametrize("request_info", [False, True])
async def test_workflow_run_rejects_invalid_oauth_consent(request_info: bool) -> None:
    link = "http://consent.example.com/authorize"

    @executor(id="consent")
    async def consent(message: Any, ctx: WorkflowContext[None, AgentResponseUpdate]) -> None:
        content = Content.from_oauth_consent_request(link)
        if request_info:
            await ctx.request_info(
                Content.from_oauth_consent_request("https://a.consent.azure-apihub.net/x"), str, request_id="valid"
            )
            await ctx.request_info(content, str, request_id="consent")
        else:
            await ctx.yield_output(AgentResponseUpdate(contents=[content]))

    workflow = WorkflowBuilder(start_executor=consent).build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    assert isinstance(events[-1], RunErrorEvent)
    assert events[-1].code == "INVALID_OAUTH_CONSENT_LINK"
    assert not any(isinstance(event, RunFinishedEvent) for event in events)
    assert not any(event.type == "TOOL_CALL_START" for event in events)
    assert not any(event.type == "CUSTOM" and getattr(event, "name", None) == "request_info" for event in events)
    assert all(link not in event.model_dump_json() for event in events)


async def test_workflow_participant_tool_call_emits_standard_tool_events() -> None:
    """Participant tool calls should use the standard AG-UI tool event lifecycle."""

    @tool
    def get_weather(city: str) -> str:
        return f"Sunny in {city}"

    invocation = 0

    async def scripted_stream(messages: Any, options: Any, **kwargs: Any) -> AsyncIterator[ChatResponseUpdate]:
        nonlocal invocation
        del messages, options, kwargs
        if invocation == 0:
            yield ChatResponseUpdate(
                contents=[
                    Content.from_function_call(
                        call_id="weather-call",
                        name="get_weather",
                        arguments={"city": "Seattle"},
                    )
                ],
                role=None,
            )
        else:
            yield ChatResponseUpdate(contents=[Content.from_text("The weather is sunny.")], role="assistant")
        invocation += 1

    participant = Agent(
        client=StreamingChatClientStub(scripted_stream),
        name="weather-agent",
        tools=[get_weather],
    )
    workflow = WorkflowBuilder(start_executor=participant, output_from="all").build()

    events = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "What is the weather in Seattle?"}]},
            workflow,
        )
    ]

    tool_events = [
        event
        for event in events
        if event.type in {"TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_RESULT", "TOOL_CALL_END"}
    ]
    assert [event.type for event in tool_events] == [
        "TOOL_CALL_START",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_END",
        "TOOL_CALL_RESULT",
    ]
    assert tool_events[0].tool_call_name == "get_weather"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert all(event.tool_call_id == "weather-call" for event in tool_events)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert not [
        event for event in events if event.type == "CUSTOM" and getattr(event, "name", None) == "workflow_output"
    ]


@pytest.mark.parametrize("intermediate", [False, True])
async def test_workflow_metadata_only_updates_do_not_emit_custom_output(intermediate: bool) -> None:
    @executor(id="participant")
    async def participant(message: Any, ctx: WorkflowContext[Any, AgentResponseUpdate]) -> None:
        del message
        update = AgentResponseUpdate(additional_properties={"custom": {"metadata": "only"}})
        await ctx.yield_output(update)

    workflow = WorkflowBuilder(
        start_executor=participant,
        output_from=[] if intermediate else [participant],
        intermediate_output_from=[participant] if intermediate else [],
    ).build()
    events = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "Test"}]},
            workflow,
        )
    ]

    assert not [
        event for event in events if event.type == "CUSTOM" and getattr(event, "name", None) == "workflow_output"
    ]
    assert not [event for event in events if event.type == "RUN_ERROR"]
    assert events[-1].type == "RUN_FINISHED"


async def test_workflow_stream_reconciles_result_from_final_response() -> None:
    """A final response should complete, but not repeat, its exposed tool call."""
    function_call = Content.from_function_call(
        call_id="weather-call",
        name="get_weather",
        arguments={"city": "Seattle"},
    )

    @executor(id="participant")
    async def participant(message: Any, ctx: WorkflowContext[Any, AgentResponse | AgentResponseUpdate]) -> None:
        del message
        await ctx.yield_output(AgentResponseUpdate(contents=[function_call], role=None))
        await ctx.yield_output(
            AgentResponse(
                messages=[
                    Message(role="assistant", contents=[function_call]),
                    Message(
                        role="tool",
                        contents=[Content.from_function_result(call_id="weather-call", result="Sunny in Seattle")],
                    ),
                    Message(role="assistant", contents=[Content.from_text("The weather is sunny.")]),
                ]
            )
        )

    workflow = WorkflowBuilder(start_executor=participant, output_from="all").build()
    events = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "What is the weather in Seattle?"}]},
            workflow,
        )
    ]

    tool_call_starts = [event for event in events if event.type == "TOOL_CALL_START"]
    assert [event.tool_call_id for event in tool_call_starts] == ["weather-call"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    tool_results = [event for event in events if event.type == "TOOL_CALL_RESULT"]
    assert [event.tool_call_id for event in tool_results] == ["weather-call"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert tool_results[0].content == "Sunny in Seattle"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


async def test_workflow_stream_does_not_repeat_finalized_result_from_latest_assistant_message() -> None:
    """A finalized assistant result should complete its exposed call exactly once."""
    function_call = Content.from_function_call(
        call_id="weather-call",
        name="get_weather",
        arguments={"city": "Seattle"},
    )
    function_result = Content.from_function_result(call_id="weather-call", result="Sunny in Seattle")

    @executor(id="participant")
    async def participant(message: Any, ctx: WorkflowContext[Any, AgentResponse | AgentResponseUpdate]) -> None:
        del message
        await ctx.yield_output(AgentResponseUpdate(contents=[function_call], role=None))
        await ctx.yield_output(
            AgentResponse(
                messages=[
                    Message(role="assistant", contents=[function_call]),
                    Message(
                        role="assistant",
                        contents=[function_result, Content.from_text("The weather is sunny.")],
                    ),
                ]
            )
        )

    workflow = WorkflowBuilder(start_executor=participant, output_from="all").build()
    events = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "What is the weather in Seattle?"}]},
            workflow,
        )
    ]

    tool_ends = [event for event in events if event.type == "TOOL_CALL_END"]
    assert [event.tool_call_id for event in tool_ends] == ["weather-call"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    tool_results = [event for event in events if event.type == "TOOL_CALL_RESULT"]
    assert [event.tool_call_id for event in tool_results] == ["weather-call"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert tool_results[0].content == "Sunny in Seattle"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert [event.delta for event in events if event.type == "TEXT_MESSAGE_CONTENT"] == [  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        "The weather is sunny."
    ]


async def test_workflow_stream_preserves_finalized_result_when_text_was_already_streamed() -> None:
    """Duplicate finalized text must not suppress its exposed tool result."""
    function_call = Content.from_function_call(
        call_id="weather-call",
        name="get_weather",
        arguments={"city": "Seattle"},
    )
    function_result = Content.from_function_result(call_id="weather-call", result="Sunny in Seattle")
    response_text = "The weather is sunny."

    @executor(id="participant")
    async def participant(message: Any, ctx: WorkflowContext[Any, AgentResponse | AgentResponseUpdate]) -> None:
        del message
        await ctx.yield_output(AgentResponseUpdate(contents=[function_call], role=None))
        await ctx.yield_output(AgentResponseUpdate(contents=[Content.from_text(response_text)], role="assistant"))
        await ctx.yield_output(
            AgentResponse(
                messages=[
                    Message(role="assistant", contents=[function_call]),
                    Message(role="assistant", contents=[function_result, Content.from_text(response_text)]),
                ]
            )
        )

    workflow = WorkflowBuilder(start_executor=participant, output_from="all").build()
    events = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "What is the weather in Seattle?"}]},
            workflow,
        )
    ]

    tool_ends = [event for event in events if event.type == "TOOL_CALL_END"]
    assert [event.tool_call_id for event in tool_ends] == ["weather-call"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    tool_results = [event for event in events if event.type == "TOOL_CALL_RESULT"]
    assert [event.tool_call_id for event in tool_results] == ["weather-call"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert tool_results[0].content == "Sunny in Seattle"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert [event.delta for event in events if event.type == "TEXT_MESSAGE_CONTENT"] == [response_text]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


async def test_workflow_stream_keeps_unexposed_finalized_results_private() -> None:
    """Finalized results must not publish calls that were never exposed during the run."""
    private_call = Content.from_function_call(
        call_id="private-call",
        name="internal_tool",
        arguments={},
    )

    @executor(id="participant")
    async def participant(message: Any, ctx: WorkflowContext[Any, AgentResponse]) -> None:
        del message
        await ctx.yield_output(
            AgentResponse(
                messages=[
                    Message(role="assistant", contents=[private_call]),
                    Message(
                        role="tool",
                        contents=[Content.from_function_result(call_id="private-call", result="private result")],
                    ),
                    Message(role="assistant", contents=[Content.from_text("Public response")]),
                ]
            )
        )

    workflow = WorkflowBuilder(start_executor=participant, output_from="all").build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    assert not [event for event in events if event.type.startswith("TOOL_CALL")]
    assert [event.delta for event in events if event.type == "TEXT_MESSAGE_CONTENT"] == ["Public response"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


async def test_workflow_stream_matches_multiple_finalized_results_by_call_id() -> None:
    """Each exposed call should receive only the finalized result carrying its call ID."""
    first_call = Content.from_function_call(call_id="call-a", name="first_tool", arguments={"value": "a"})
    second_call = Content.from_function_call(call_id="call-b", name="second_tool", arguments={"value": "b"})

    @executor(id="participant")
    async def participant(message: Any, ctx: WorkflowContext[Any, AgentResponse | AgentResponseUpdate]) -> None:
        del message
        await ctx.yield_output(AgentResponseUpdate(contents=[first_call], role=None))
        await ctx.yield_output(AgentResponseUpdate(contents=[second_call], role=None))
        await ctx.yield_output(
            AgentResponse(
                messages=[
                    Message(role="assistant", contents=[first_call, second_call]),
                    Message(role="tool", contents=[Content.from_function_result(call_id="call-b", result="result-b")]),
                    Message(role="tool", contents=[Content.from_function_result(call_id="call-a", result="result-a")]),
                ]
            )
        )

    workflow = WorkflowBuilder(start_executor=participant, output_from="all").build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    tool_results = [event for event in events if event.type == "TOOL_CALL_RESULT"]
    assert {
        event.tool_call_id: event.content  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        for event in tool_results
    } == {
        "call-a": "result-a",
        "call-b": "result-b",
    }


async def test_workflow_run_passthroughs_ag_ui_base_events():
    """Workflow outputs that are AG-UI BaseEvent instances should be emitted directly."""

    @executor(id="stateful")
    async def stateful(message: Any, ctx: WorkflowContext[Any, StateSnapshotEvent]) -> None:
        await ctx.yield_output(StateSnapshotEvent(type=EventType.STATE_SNAPSHOT, snapshot={"active_agent": "flights"}))

    workflow = WorkflowBuilder(start_executor=stateful).build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    snapshots = [event for event in events if event.type == "STATE_SNAPSHOT"]
    assert len(snapshots) == 1
    assert snapshots[0].snapshot["active_agent"] == "flights"  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


async def test_workflow_run_plain_text_follow_up_does_not_infer_interrupt_response():
    """User follow-up text should not be coerced into request_info responses for workflows."""

    @executor(id="requester")
    async def requester(message: Any, ctx: WorkflowContext) -> None:
        del message
        await ctx.request_info(
            {
                "message": "Choose a flight",
                "options": [{"airline": "KLM"}, {"airline": "United"}],
                "agent": "flights",
            },
            dict,
            request_id="flights-choice",
        )

    workflow = WorkflowBuilder(start_executor=requester).build()
    _ = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    follow_up_events = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "flights-choice",
                                "type": "function",
                                "function": {"name": "request_info", "arguments": "{}"},
                            }
                        ],
                    },
                    {"role": "user", "content": "I prefer KLM please"},
                ]
            },
            workflow,
        )
    ]

    follow_up_types = [event.type for event in follow_up_events]
    assert follow_up_types == ["RUN_STARTED", "RUN_ERROR"]
    run_error = [event for event in follow_up_events if event.type == "RUN_ERROR"][0]
    assert getattr(run_error, "code") == "WORKFLOW_RESUME_REQUIRED"


async def test_workflow_run_empty_turn_with_pending_request_emits_run_error():
    """An empty turn with pending workflow interrupts must provide resume entries."""

    @executor(id="requester")
    async def requester(message: Any, ctx: WorkflowContext) -> None:
        del message
        await ctx.request_info({"prompt": "choose"}, dict, request_id="pick-one")

    workflow = WorkflowBuilder(start_executor=requester).build()
    _ = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    events = [event async for event in run_workflow_stream({"messages": []}, workflow)]
    types = [event.type for event in events]
    assert types == ["RUN_STARTED", "RUN_ERROR"]
    run_error = [event for event in events if event.type == "RUN_ERROR"][0]
    assert getattr(run_error, "code") == "WORKFLOW_RESUME_REQUIRED"


async def test_workflow_run_does_not_cancel_until_resolved_siblings_validate() -> None:
    """A malformed resolved workflow sibling leaves a cancelled request pending."""
    cancelled_call = Content.from_function_call(
        call_id="call-cancelled",
        name="write_record",
        arguments={"value": "cancelled"},
    )
    resolved_call = Content.from_function_call(
        call_id="call-resolved",
        name="write_record",
        arguments={"value": "resolved"},
    )
    pending = {
        "approval-cancelled": SimpleNamespace(
            request_id="approval-cancelled",
            data=Content.from_function_approval_request(id="approval-cancelled", function_call=cancelled_call),
            response_type=Content,
        ),
        "approval-resolved": SimpleNamespace(
            request_id="approval-resolved",
            data=Content.from_function_approval_request(id="approval-resolved", function_call=resolved_call),
            response_type=Content,
        ),
    }

    async def get_pending_request_info_events() -> dict[str, Any]:
        return dict(pending)

    runner_context = SimpleNamespace(
        get_pending_request_info_events=get_pending_request_info_events,
        _pending_request_info_events=pending,
    )
    workflow = SimpleNamespace(_runner_context=runner_context)

    events = [
        event
        async for event in run_workflow_stream(
            {
                "runId": "run-mixed-invalid",
                "threadId": "thread-mixed-invalid",
                "messages": [],
                "resume": [
                    {"interruptId": "approval-cancelled", "status": "cancelled"},
                    {
                        "interruptId": "approval-resolved",
                        "status": "resolved",
                        "payload": {"approved": True, "editedArgs": "not an object"},
                    },
                ],
            },
            cast(Any, workflow),
        )
    ]

    assert [event.type for event in events] == ["RUN_STARTED", "RUN_ERROR"]
    assert getattr(events[-1], "code") == "WORKFLOW_RESUME_INVALID_RESPONSE"
    assert set(runner_context._pending_request_info_events) == {"approval-cancelled", "approval-resolved"}


async def test_workflow_run_agent_response_output_uses_latest_assistant_message_only() -> None:
    """Conversation payload outputs should not flatten full history into one assistant message."""

    @executor(id="responder")
    async def responder(message: Any, ctx: WorkflowContext[Any, AgentResponse]) -> None:
        del message
        response = AgentResponse(
            messages=[
                Message(role="user", contents=[Content.from_text("My order arrived damaged")]),
                Message(
                    role="assistant",
                    contents=[Content.from_text("Order Agent: Got it. I submitted the replacement request.")],
                ),
            ]
        )
        await ctx.yield_output(response)

    workflow = WorkflowBuilder(start_executor=responder).build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    text_deltas = [event.delta for event in events if event.type == "TEXT_MESSAGE_CONTENT"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert text_deltas == ["Order Agent: Got it. I submitted the replacement request."]


async def test_workflow_run_skips_duplicate_text_from_conversation_snapshot() -> None:
    """Do not emit duplicate assistant text when a snapshot repeats the latest output."""

    @executor(id="responder")
    async def responder(message: Any, ctx: WorkflowContext[Any, Any]) -> None:
        del message
        duplicate_text = "Order Agent: Got it. I submitted the replacement request."
        await ctx.yield_output(duplicate_text)
        await ctx.yield_output(
            AgentResponse(
                messages=[
                    Message(role="user", contents=[Content.from_text("standard")]),
                    Message(role="assistant", contents=[Content.from_text(duplicate_text)]),
                ]
            )
        )

    workflow = WorkflowBuilder(start_executor=responder).build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    text_deltas = [event.delta for event in events if event.type == "TEXT_MESSAGE_CONTENT"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert text_deltas == ["Order Agent: Got it. I submitted the replacement request."]


async def test_workflow_run_skips_consecutive_duplicate_text_outputs() -> None:
    """Do not emit duplicate assistant text when consecutive outputs are identical."""

    @executor(id="responder")
    async def responder(message: Any, ctx: WorkflowContext[Any, Any]) -> None:
        del message
        duplicate_text = "Order Agent: Replacement processed. Case complete."
        await ctx.yield_output(duplicate_text)
        await ctx.yield_output(duplicate_text)

    workflow = WorkflowBuilder(start_executor=responder).build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    text_deltas = [event.delta for event in events if event.type == "TEXT_MESSAGE_CONTENT"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert text_deltas == ["Order Agent: Replacement processed. Case complete."]


async def test_workflow_run_skips_final_snapshot_when_streamed_chunks_already_match() -> None:
    """Do not append full snapshot text when prior chunk outputs already formed the same message."""

    @executor(id="responder")
    async def responder(message: Any, ctx: WorkflowContext[Any, Any]) -> None:
        del message
        full_text = (
            "Your replacement request for order 28939393 has been submitted with expedited shipping, "
            "as you requested.\n\nCase complete."
        )
        await ctx.yield_output(
            "Your replacement request for order 28939393 has been submitted with expedited shipping, "
        )
        await ctx.yield_output("as you requested.\n\nCase complete.")
        await ctx.yield_output(
            AgentResponse(
                messages=[
                    Message(role="user", contents=[Content.from_text("My order is 28939393.")]),
                    Message(role="assistant", contents=[Content.from_text(full_text)]),
                ]
            )
        )

    workflow = WorkflowBuilder(start_executor=responder).build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    text_deltas = [event.delta for event in events if event.type == "TEXT_MESSAGE_CONTENT"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert text_deltas == [
        "Your replacement request for order 28939393 has been submitted with expedited shipping, ",
        "as you requested.\n\nCase complete.",
    ]


async def test_workflow_run_usage_content_emits_custom_usage_event() -> None:
    """Usage output from workflows should be surfaced as a custom usage event."""

    @executor(id="usage")
    async def usage(message: Any, ctx: WorkflowContext[Any, Content]) -> None:
        del message
        await ctx.yield_output(
            Content.from_usage(
                {
                    "input_token_count": 12,
                    "output_token_count": 6,
                    "total_token_count": 18,
                }
            )
        )

    workflow = WorkflowBuilder(start_executor=usage).build()
    events = [event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)]

    usage_events = [event for event in events if event.type == "CUSTOM" and event.name == "usage"]  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert len(usage_events) == 1
    assert usage_events[0].value["input_token_count"] == 12  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert usage_events[0].value["output_token_count"] == 6  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert usage_events[0].value["total_token_count"] == 18  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


async def test_workflow_run_accepts_multimodal_input_messages() -> None:
    """Workflow runner should normalize multimodal input into workflow Message content."""

    class CapturingWorkflow:
        def __init__(self) -> None:
            self.captured_message: list[Message] | None = None

        def run(self, **kwargs: Any):
            self.captured_message = cast(list[Message] | None, kwargs.get("message"))

            async def _stream():
                yield SimpleNamespace(type="started")

            return _stream()

    workflow = CapturingWorkflow()
    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Please analyze this image"},
                            {
                                "type": "image",
                                "source": {
                                    "type": "url",
                                    "url": "https://example.com/diagram.png",
                                    "mimeType": "image/png",
                                },
                            },
                        ],
                    }
                ]
            },
            cast(Any, workflow),
        )
    ]

    event_types = [event.type for event in events]
    assert "RUN_STARTED" in event_types
    assert "RUN_FINISHED" in event_types
    assert "RUN_ERROR" not in event_types

    assert workflow.captured_message is not None
    assert len(workflow.captured_message) == 1
    user_message = workflow.captured_message[0]
    assert user_message.role == "user"
    assert len(user_message.contents) == 2
    assert user_message.contents[0].type == "text"
    assert user_message.contents[0].text == "Please analyze this image"
    assert user_message.contents[1].type == "uri"
    assert user_message.contents[1].uri == "https://example.com/diagram.png"


def test_coerce_message_accepts_string_payload() -> None:
    """String values should coerce into a user Message with one text content."""
    message = _coerce_message("Please continue")
    assert message is not None
    assert message.role == "user"
    assert len(message.contents) == 1
    assert message.contents[0].type == "text"
    assert message.contents[0].text == "Please continue"


def test_coerce_message_accepts_content_key_variant() -> None:
    """The 'content' key variant should map into Message.contents."""
    message = _coerce_message({"role": "assistant", "content": {"type": "text", "content": "Done"}})
    assert message is not None
    assert message.role == "assistant"
    assert len(message.contents) == 1
    assert message.contents[0].type == "text"
    assert message.contents[0].text == "Done"


def test_coerce_response_for_request_bool_int_float_and_mismatch() -> None:
    """Scalar coercion should enforce bool/int/float rules and return None on mismatches."""
    bool_request = SimpleNamespace(response_type=bool)
    assert _coerce_response_for_request(bool_request, True) is True
    assert _coerce_response_for_request(bool_request, "true") is True
    assert _coerce_response_for_request(bool_request, 1) is None

    int_request = SimpleNamespace(response_type=int)
    assert _coerce_response_for_request(int_request, 7) == 7
    assert _coerce_response_for_request(int_request, "7") == 7
    assert _coerce_response_for_request(int_request, True) is None

    float_request = SimpleNamespace(response_type=float)
    assert _coerce_response_for_request(float_request, 2) == 2
    assert _coerce_response_for_request(float_request, "2.5") == 2.5
    assert _coerce_response_for_request(float_request, True) is None

    dict_request = SimpleNamespace(response_type=dict)
    assert _coerce_response_for_request(dict_request, "[1,2,3]") is None


def test_coerce_response_for_request_builds_dataclass_from_json() -> None:
    """JSON objects should map onto dataclass response types such as plan review."""
    request = SimpleNamespace(response_type=MagenticPlanReviewResponse)

    approved = _coerce_response_for_request(request, {"review": []})
    assert isinstance(approved, MagenticPlanReviewResponse)
    assert approved.review == []

    revised = _coerce_response_for_request(request, '{"review": [{"role": "user", "content": "add tests"}]}')
    assert isinstance(revised, MagenticPlanReviewResponse)
    assert len(revised.review) == 1
    assert revised.review[0].text == "add tests"

    from_strings = _coerce_response_for_request(request, {"review": ["add tests"]})
    assert isinstance(from_strings, MagenticPlanReviewResponse)
    assert from_strings.review[0].text == "add tests"

    assert _coerce_response_for_request(request, {"unknown": 1}) is None
    assert _coerce_response_for_request(request, "approve") is None


def test_coerce_response_for_request_leaves_non_message_fields_untouched() -> None:
    """Message normalization must follow field annotations, not payload shape."""

    @dataclass
    class Tagged:
        note: Message
        revision: Message | None
        metadata: dict[str, str]

    request = SimpleNamespace(response_type=Tagged)
    message_shaped = {"role": "admin", "content": "keep raw"}

    tagged = _coerce_response_for_request(
        request,
        {
            "note": {"role": "user", "content": "translate me"},
            "revision": {"role": "user", "content": "optional fields too"},
            "metadata": message_shaped,
        },
    )
    assert isinstance(tagged, Tagged)
    assert tagged.note.text == "translate me"
    assert tagged.revision is not None
    assert tagged.revision.text == "optional fields too"
    assert tagged.metadata == message_shaped


def test_coerce_response_for_request_rejects_malformed_message_field_payloads() -> None:
    """A Message-typed field that is not message-shaped must fail, not crash normalization."""

    @dataclass
    class Review:
        notes: list[Message]

    request = SimpleNamespace(response_type=Review)

    assert _coerce_response_for_request(request, {"notes": "not-a-list"}) is None
    assert _coerce_response_for_request(request, {"notes": [42]}) is None


def test_coerce_response_for_request_skips_normalization_without_resolvable_hints() -> None:
    """Unresolvable annotations skip message normalization instead of failing the resume."""

    mystery_type = make_dataclass("Mystery", [("value", "DoesNotExist")])
    request = SimpleNamespace(response_type=mystery_type)

    mystery = _coerce_response_for_request(request, {"value": 1})
    assert type(mystery) is mystery_type
    assert vars(mystery) == {"value": 1}


def test_coerce_response_for_request_builds_pydantic_model_from_json() -> None:
    """JSON objects should validate into pydantic response types."""

    class ReviewDecision(BaseModel):
        approved: bool

    request = SimpleNamespace(response_type=ReviewDecision)

    decision = _coerce_response_for_request(request, {"approved": True})
    assert isinstance(decision, ReviewDecision)
    assert decision.approved is True

    assert _coerce_response_for_request(request, {"approved": "not-a-bool"}) is None


@pytest.mark.parametrize("emit_started", [False, True])
async def test_workflow_run_emits_run_error_when_stream_raises(
    emit_started: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Stream failures retain server diagnostics, not exception text on the wire."""
    private_detail = "SYNTHETIC_BACKEND_RESPONSE"
    failure = RuntimeError(f"workflow stream exploded: {private_detail}")
    caplog.set_level(logging.ERROR, logger="agent_framework_ag_ui._workflow_run")

    class FailingWorkflow:
        def run(self, **kwargs: Any) -> AsyncIterator[WorkflowEvent]:
            del kwargs

            async def _stream() -> AsyncIterator[WorkflowEvent]:
                if emit_started:
                    yield WorkflowEvent("started")
                    yield WorkflowEvent("output", data="Public progress")
                raise failure

            return _stream()

    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]},
            cast(Any, FailingWorkflow()),
        )
    ]

    event_types = [event.type for event in events]
    assert event_types[0] == "RUN_STARTED"
    assert event_types[-1] == "RUN_ERROR"
    assert event_types.count("RUN_ERROR") == 1
    assert "RUN_FINISHED" not in event_types
    if emit_started:
        assert event_types.index("TEXT_MESSAGE_END") < event_types.index("RUN_ERROR")
    run_error = next(event for event in events if event.type == "RUN_ERROR")
    assert run_error.code == "RuntimeError"
    assert run_error.message == "Workflow execution failed."
    records = [record for record in caplog.records if record.name == "agent_framework_ag_ui._workflow_run"]
    assert len(records) == 1
    assert records[0].exc_info and records[0].exc_info[1] is failure
    wire = "\n".join(event.model_dump_json(by_alias=True, exclude_none=True) for event in events)
    assert private_detail not in wire
    assert "workflow stream exploded" not in wire


# ── Helper function unit tests ──


class TestPendingRequestEvents:
    """Tests for _pending_request_events helper."""

    async def test_no_runner_context(self):
        """Workflow without _runner_context returns empty dict."""
        workflow = SimpleNamespace()
        result = await _pending_request_events(cast(Any, workflow))
        assert result == {}

    async def test_runner_context_missing_get_pending(self):
        """Runner context without get_pending_request_info_events returns empty."""
        workflow = SimpleNamespace(_runner_context=SimpleNamespace())
        result = await _pending_request_events(cast(Any, workflow))
        assert result == {}

    async def test_get_pending_returns_non_dict(self):
        """get_pending returning non-dict returns empty dict."""

        async def get_pending():
            return ["not", "a", "dict"]

        workflow = SimpleNamespace(_runner_context=SimpleNamespace(get_pending_request_info_events=get_pending))
        result = await _pending_request_events(cast(Any, workflow))
        assert result == {}


class TestInterruptEntryForRequestEvent:
    """Tests for _interrupt_entry_for_request_event helper."""

    def test_request_id_none(self):
        """request_id=None returns None."""
        event = SimpleNamespace(request_id=None)
        assert _interrupt_entry_for_request_event(event) is None

    def test_dict_data_used_directly(self):
        """Dict data is used as interrupt value."""
        event = SimpleNamespace(request_id="r1", data={"key": "val"})
        result = _interrupt_entry_for_request_event(event)
        assert result is not None
        assert result["id"] == "r1"
        assert result["reason"] == "input_required"
        assert result["value"] == {"key": "val"}
        assert result["metadata"]["agent_framework"]["type"] == "workflow_request_info"
        assert result["metadata"]["agent_framework"]["request_id"] == "r1"

    def test_non_dict_data_wrapped(self):
        """Non-dict data is wrapped in {data: ...}."""
        event = SimpleNamespace(request_id="r1", data="text")
        result = _interrupt_entry_for_request_event(event)
        assert result is not None
        assert result["id"] == "r1"
        assert result["reason"] == "input_required"
        assert result["value"] == {"data": "text"}
        assert result["metadata"]["agent_framework"]["value"] == {"data": "text"}


class TestRequestPayloadFromRequestEvent:
    """Tests for _request_payload_from_request_event helper."""

    def test_falsy_request_id_returns_none(self):
        """Empty string request_id returns None."""
        event = SimpleNamespace(request_id="", request_type=None, response_type=None, data=None)
        assert _request_payload_from_request_event(event) is None


class TestCoerceJsonValue:
    """Tests for _coerce_json_value helper."""

    def test_empty_string(self):
        """Empty string returns original value."""
        assert _coerce_json_value("") == ""

    def test_whitespace_string(self):
        """Whitespace-only string returns original value."""
        assert _coerce_json_value("   ") == "   "

    def test_valid_json_parsed(self):
        """Valid JSON string is parsed."""
        assert _coerce_json_value('{"a": 1}') == {"a": 1}

    def test_invalid_json_returned_as_is(self):
        """Invalid JSON string returned as-is."""
        assert _coerce_json_value("not json") == "not json"

    def test_non_string_returned_as_is(self):
        """Non-string values returned as-is."""
        assert _coerce_json_value(42) == 42
        assert _coerce_json_value(None) is None


class TestCoerceContent:
    """Tests for _coerce_content helper."""

    def test_already_content(self):
        """Content object returned as-is."""
        content = Content.from_text(text="hello")
        assert _coerce_content(content) is content

    def test_non_dict_returns_none(self):
        """Non-dict value (after JSON parse) returns None."""
        assert _coerce_content([1, 2, 3]) is None
        assert _coerce_content(42) is None

    def test_auto_function_approval_response_type_attempted(self):
        """Dict with approved+id+function_call triggers the auto-type detection path."""
        # The function injects type="function_approval_response" into a copy,
        # but Content.from_dict may fail for complex nested types - returns None.
        value = {
            "approved": True,
            "id": "a1",
            "function_call": {"call_id": "c1", "name": "fn", "arguments": "{}"},
        }
        # Exercises the auto-detection code path even though result is None
        result = _coerce_content(value)
        assert result is None  # from_dict fails for this shape

    def test_valid_text_content_dict(self):
        """Dict with type=text converts successfully."""
        result = _coerce_content({"type": "text", "text": "hello"})
        assert result is not None
        assert result.type == "text"
        assert result.text == "hello"


class TestCoerceMessageContent:
    """Tests for _coerce_message_content helper."""

    def test_string_content(self):
        """String content creates text Content."""
        result = _coerce_message_content("hello")
        assert result is not None
        assert result.type == "text"
        assert result.text == "hello"

    def test_already_content_object(self):
        """Content object returned as-is."""
        content = Content.from_text(text="test")
        assert _coerce_message_content(content) is content

    def test_none_input_returns_none(self):
        """None input returns None."""
        assert _coerce_message_content(None) is None


class TestCoerceMessage:
    """Tests for _coerce_message helper."""

    def test_already_message(self):
        """Message object returned as-is."""
        msg = Message(role="user", contents=[Content.from_text(text="hi")])
        assert _coerce_message(msg) is msg

    def test_non_dict_non_str_returns_none(self):
        """Non-dict/str (e.g. int) returns None."""
        assert _coerce_message(123) is None

    def test_empty_contents(self):
        """Dict with no contents key gets empty text content."""
        msg = _coerce_message({"role": "user"})
        assert msg is not None
        assert len(msg.contents) == 1
        assert msg.contents[0].text == ""

    def test_dict_with_content_key_variant(self):
        """'content' key maps to contents."""
        msg = _coerce_message({"role": "assistant", "content": "Done"})
        assert msg is not None
        assert msg.role == "assistant"
        assert len(msg.contents) == 1


class TestCoerceResponseForRequest:
    """Tests for _coerce_response_for_request helper."""

    def test_response_type_none(self):
        """None response_type returns candidate as-is."""
        event = SimpleNamespace(response_type=None)
        assert _coerce_response_for_request(event, "hello") == "hello"

    def test_response_type_any(self):
        """Any response_type returns candidate as-is."""
        event = SimpleNamespace(response_type=Any)
        assert _coerce_response_for_request(event, {"a": 1}) == {"a": 1}

    def test_list_coercion_bare_list(self):
        """list without type args passes through."""
        event = SimpleNamespace(response_type=list)
        assert _coerce_response_for_request(event, [1, 2]) == [1, 2]

    def test_list_content_coercion(self):
        """list[Content] coerces dicts to Content objects."""
        event = SimpleNamespace(response_type=list[Content])
        result = _coerce_response_for_request(event, [{"type": "text", "text": "hi"}])
        assert result is not None
        assert len(result) == 1
        assert isinstance(result[0], Content)

    def test_list_message_coercion(self):
        """list[Message] coerces dicts to Message objects."""
        event = SimpleNamespace(response_type=list[Message])
        result = _coerce_response_for_request(event, [{"role": "user", "contents": [{"type": "text", "text": "hi"}]}])
        assert result is not None
        assert len(result) == 1
        assert isinstance(result[0], Message)

    def test_list_coercion_fails_returns_none(self):
        """list coercion returns None when items can't be converted."""
        event = SimpleNamespace(response_type=list[Content])
        result = _coerce_response_for_request(event, [None])
        assert result is None

    def test_str_coercion_from_dict(self):
        """str type coerces dict to JSON string."""
        event = SimpleNamespace(response_type=str)
        result = _coerce_response_for_request(event, {"a": 1})
        assert isinstance(result, str)
        assert '"a"' in result

    def test_unknown_type_mismatch(self):
        """Custom class type returns None for non-instance."""

        class Custom:
            pass

        event = SimpleNamespace(response_type=Custom)
        assert _coerce_response_for_request(event, "not_custom") is None

    def test_unknown_type_match(self):
        """Custom class type returns object if isinstance matches."""

        class Custom:
            pass

        obj = Custom()
        event = SimpleNamespace(response_type=Custom)
        assert _coerce_response_for_request(event, obj) is obj


class TestSinglePendingResponseFromValue:
    """Tests for _single_pending_response_from_value helper."""

    def test_missing_request_id(self):
        """Event with no request_id returns empty dict."""
        event = SimpleNamespace(response_type=str)
        pending = {"key": event}
        result = _single_pending_response_from_value(pending, "value")
        assert result == {}

    def test_multiple_pending_returns_empty(self):
        """Multiple pending events returns empty dict (ambiguous)."""
        e1 = SimpleNamespace(request_id="r1", response_type=str)
        e2 = SimpleNamespace(request_id="r2", response_type=str)
        result = _single_pending_response_from_value({"r1": e1, "r2": e2}, "val")
        assert result == {}


class TestCoerceResponsesForPendingRequests:
    """Tests for _coerce_responses_for_pending_requests helper."""

    def test_failed_coercion_skipped(self):
        """Incompatible type causes response to be skipped."""
        event = SimpleNamespace(response_type=bool)
        responses = {"r1": "not_a_bool"}
        pending = {"r1": event}
        result = _coerce_responses_for_pending_requests(responses, pending)
        assert "r1" not in result

    def test_unknown_request_id_preserved(self):
        """Responses for unknown request IDs are preserved as-is."""
        responses = {"unknown_id": "value"}
        pending = {}  # type: ignore[var-annotated]
        result = _coerce_responses_for_pending_requests(responses, pending)
        assert result == {"unknown_id": "value"}

    def test_empty_responses(self):
        """Empty responses dict returns responses unchanged."""
        result = _coerce_responses_for_pending_requests({}, {"r1": SimpleNamespace()})
        assert result == {}


class TestCoerceResponsesForPendingRequestsStrict:
    """Tests for strict pending request response coercion."""

    def test_event_request_id_alias_is_validated(self) -> None:
        """Responses addressed to event.request_id are type-checked even when dict keys differ."""
        event = SimpleNamespace(request_id="canonical-request", response_type=bool)

        responses, error = _coerce_responses_for_pending_requests_strict(
            {"canonical-request": "not-a-bool"},
            {"runner-context-key": event},
        )

        assert responses == {}
        assert error is not None
        assert error.code == "WORKFLOW_RESUME_INVALID_RESPONSE"


class TestMessageRoleValue:
    """Tests for _message_role_value helper."""

    def test_string_role(self):
        """String role returned directly."""
        msg = Message(role="user", contents=[])
        assert _message_role_value(msg) == "user"

    def test_enum_role(self):
        """Enum-like role gets .value."""

        class Role(Enum):
            USER = "user"

        msg = SimpleNamespace(role=Role.USER)
        assert _message_role_value(cast(Any, msg)) == "user"


class TestLatestUserText:
    """Tests for _latest_user_text helper."""

    def test_only_assistant_messages(self):
        """Only assistant messages returns None."""
        messages = [Message(role="assistant", contents=[Content.from_text(text="hi")])]
        assert _latest_user_text(messages) is None

    def test_user_with_non_text_content(self):
        """User message with only non-text content returns None."""
        messages = [
            Message(role="user", contents=[Content.from_function_call(call_id="c1", name="fn", arguments="{}")])
        ]
        assert _latest_user_text(messages) is None

    def test_user_with_empty_text(self):
        """User message with empty/whitespace text returns None."""
        messages = [Message(role="user", contents=[Content.from_text(text="   ")])]
        assert _latest_user_text(messages) is None


class TestLatestAssistantContents:
    """Tests for _latest_assistant_contents helper."""

    def test_no_assistant_messages(self):
        """Only user messages returns None."""
        messages = [Message(role="user", contents=[Content.from_text(text="hi")])]
        assert _latest_assistant_contents(messages) is None

    def test_assistant_with_empty_contents(self):
        """Assistant message with empty contents returns None."""
        messages = [Message(role="assistant", contents=[])]
        assert _latest_assistant_contents(messages) is None


class TestTextFromContents:
    """Tests for _text_from_contents helper."""

    def test_empty_text_skipped(self):
        """Empty string text content is skipped."""
        contents = [Content.from_text(text="")]
        assert _text_from_contents(contents) is None

    def test_non_text_content_skipped(self):
        """Non-text content types are skipped."""
        contents = [Content.from_function_call(call_id="c1", name="fn", arguments="{}")]
        assert _text_from_contents(contents) is None


class TestWorkflowInterruptEventValue:
    """Tests for _workflow_interrupt_event_value helper."""

    def test_none_data(self):
        """None data returns None."""
        assert _workflow_interrupt_event_value({"data": None}) is None

    def test_string_data(self):
        """String data returned directly."""
        assert _workflow_interrupt_event_value({"data": "text"}) == "text"

    def test_dict_data_serialized(self):
        """Dict data is JSON-serialized."""
        result = _workflow_interrupt_event_value({"data": {"key": "val"}})
        assert json.loads(result) == {"key": "val"}  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]


class TestWorkflowPayloadToContents:
    """Tests for _workflow_payload_to_contents helper."""

    def test_none_payload(self):
        """None payload returns None."""
        assert _workflow_payload_to_contents(None) is None

    def test_non_assistant_message(self):
        """User Message returns None."""
        msg = Message(role="user", contents=[Content.from_text(text="hi")])
        assert _workflow_payload_to_contents(msg) is None

    def test_agent_response_update_non_assistant(self):
        """AgentResponseUpdate with user role returns None."""
        update = AgentResponseUpdate(contents=[Content.from_text(text="hi")], role="user")
        assert _workflow_payload_to_contents(update) is None

    def test_agent_response_update_none_role(self):
        """AgentResponseUpdate with None role keeps text (role-less continuation chunks)."""
        text = Content.from_text(text="hi")
        update = AgentResponseUpdate(contents=[text], role=None)
        assert _workflow_payload_to_contents(update) == [text]

    def test_agent_response_update_function_call_without_role(self) -> None:
        """Function call content passes through without role metadata."""
        function_call = Content.from_function_call(call_id="call-1", name="search", arguments={"query": "weather"})
        update = AgentResponseUpdate(contents=[function_call], role=None)

        assert _workflow_payload_to_contents(update) == [function_call]

    def test_agent_response_update_function_result_with_tool_role(self) -> None:
        """Function result content passes through with the tool role."""
        function_result = Content.from_function_result(call_id="call-1", result={"temperature": 72})
        update = AgentResponseUpdate(contents=[function_result], role="tool")

        assert _workflow_payload_to_contents(update) == [function_result]

    def test_agent_response_update_approval_request_without_role(self) -> None:
        """Approval request content is excluded from the role bypass.

        Workflow approvals resume through request_info pending state; an approval interrupt
        emitted from streamed content would have no pending request to resume against.
        """
        function_call = Content.from_function_call(call_id="call-1", name="search", arguments={"query": "weather"})
        approval_request = Content.from_function_approval_request(id="approval-1", function_call=function_call)
        update = AgentResponseUpdate(contents=[approval_request], role=None)

        assert _workflow_payload_to_contents(update) is None

    def test_agent_response_update_mcp_tool_call_without_role(self) -> None:
        """MCP server tool call content passes through without role metadata."""
        mcp_call = Content.from_mcp_server_tool_call(call_id="mcp-1", tool_name="search", arguments={"q": "weather"})
        update = AgentResponseUpdate(contents=[mcp_call], role=None)

        assert _workflow_payload_to_contents(update) == [mcp_call]

    def test_agent_response_update_mcp_tool_result_without_role(self) -> None:
        """MCP server tool result content passes through without role metadata."""
        mcp_result = Content.from_mcp_server_tool_result(call_id="mcp-1", output={"temperature": 72})
        update = AgentResponseUpdate(contents=[mcp_result], role=None)

        assert _workflow_payload_to_contents(update) == [mcp_result]

    def test_agent_response_update_mixed_content_without_role(self) -> None:
        """Role-less updates keep both text and tool content in order."""
        text = Content.from_text(text="calling the tool")
        function_call = Content.from_function_call(call_id="call-1", name="search", arguments={"query": "weather"})
        update = AgentResponseUpdate(contents=[text, function_call], role=None)

        assert _workflow_payload_to_contents(update) == [text, function_call]

    def test_agent_response_update_explicit_non_assistant_role_drops_text(self) -> None:
        """An explicit non-assistant role still keeps only tool content and drops text."""
        text = Content.from_text(text="calling the tool")
        function_call = Content.from_function_call(call_id="call-1", name="search", arguments={"query": "weather"})
        update = AgentResponseUpdate(contents=[text, function_call], role="tool")

        assert _workflow_payload_to_contents(update) == [function_call]

    def test_agent_response_update_assistant_text(self) -> None:
        """Assistant text content continues to pass through."""
        text = Content.from_text(text="hi")
        update = AgentResponseUpdate(contents=[text], role="assistant")

        assert _workflow_payload_to_contents(update) == [text]

    def test_list_with_none_item(self):
        """List containing None causes None return."""
        result = _workflow_payload_to_contents([Content.from_text(text="hi"), None])
        assert result is None

    def test_empty_list(self):
        """Empty list returns None."""
        assert _workflow_payload_to_contents([]) is None

    def test_string_payload(self):
        """String payload creates text content."""
        result = _workflow_payload_to_contents("hello")
        assert result is not None
        assert len(result) == 1
        assert result[0].type == "text"

    def test_content_payload(self):
        """Single Content returned as list."""
        content = Content.from_text(text="test")
        result = _workflow_payload_to_contents(content)
        assert result == [content]

    def test_unknown_type_returns_none(self):
        """Unknown types return None."""
        assert _workflow_payload_to_contents(42) is None


class TestCustomEventValue:
    """Tests for _custom_event_value helper."""

    def test_event_with_data(self):
        """Event with .data attribute returns data."""
        event = SimpleNamespace(type="custom", data={"progress": 50})
        assert _custom_event_value(event) == {"progress": 50}

    def test_event_without_data(self):
        """Event without .data returns filtered custom fields."""
        event = SimpleNamespace(type="custom", data=None, custom_field="value")
        result = _custom_event_value(event)
        assert result == {"custom_field": "value"}

    def test_event_with_no_custom_fields(self):
        """Event with only base fields returns None."""
        event = SimpleNamespace(type="custom", data=None)
        result = _custom_event_value(event)
        assert result is None


class TestDetailsMessage:
    """Tests for _details_message helper."""

    def test_none_details(self):
        """None details returns default message."""
        assert _details_message(None) == "Workflow execution failed."

    def test_details_with_message(self):
        """Details with .message attribute uses it."""
        details = SimpleNamespace(message="Custom error")
        assert _details_message(details) == "Custom error"

    def test_details_with_empty_message(self):
        """Details with empty .message falls back to str()."""
        details = SimpleNamespace(message="")
        result = _details_message(details)
        assert "message=" in result or result == str(details)

    def test_details_without_message(self):
        """Details without .message uses str()."""
        assert _details_message("plain string") == "plain string"


class TestDetailsCode:
    """Tests for _details_code helper."""

    def test_none_details(self):
        """None details returns None."""
        assert _details_code(None) is None

    def test_details_with_error_type(self):
        """Details with .error_type returns it."""
        details = SimpleNamespace(error_type="ValueError")
        assert _details_code(details) == "ValueError"

    def test_details_with_empty_error_type(self):
        """Details with empty .error_type returns None."""
        details = SimpleNamespace(error_type="")
        assert _details_code(details) is None

    def test_details_without_error_type(self):
        """Details without .error_type returns None."""
        details = SimpleNamespace(message="err")
        assert _details_code(details) is None


class TestExtractResponsesFromMessages:
    """Tests for _extract_responses_from_messages helper."""

    def test_function_result_extracted(self):
        """function_result content is extracted keyed by call_id."""
        result = Content.from_function_result(call_id="call-1", result="ok")
        messages = [Message(role="tool", contents=[result])]
        responses = _extract_responses_from_messages(messages)
        assert responses == {"call-1": "ok"}

    def test_function_result_without_call_id_skipped(self):
        """function_result with no call_id is ignored."""
        result = Content.from_function_result(call_id="", result="ok")
        messages = [Message(role="tool", contents=[result])]
        responses = _extract_responses_from_messages(messages)
        assert responses == {}

    def test_function_approval_response_extracted(self):
        """function_approval_response content is extracted keyed by id."""
        func_call = Content.from_function_call(
            call_id="call-1",
            name="do_action",
            arguments={"x": 1},
        )
        approval = Content.from_function_approval_response(
            approved=True,
            id="approval-1",
            function_call=func_call,
        )
        messages = [Message(role="user", contents=[approval])]
        responses = _extract_responses_from_messages(messages)
        assert "approval-1" in responses
        assert responses["approval-1"]["approved"] is True
        assert responses["approval-1"]["id"] == "approval-1"
        assert "function_call" in responses["approval-1"]

    def test_denied_approval_response_extracted(self):
        """Denied function_approval_response is extracted with approved=False."""
        func_call = Content.from_function_call(
            call_id="call-2",
            name="delete_item",
            arguments={},
        )
        approval = Content.from_function_approval_response(
            approved=False,
            id="approval-2",
            function_call=func_call,
        )
        messages = [Message(role="user", contents=[approval])]
        responses = _extract_responses_from_messages(messages)
        assert "approval-2" in responses
        assert responses["approval-2"]["approved"] is False

    def test_mixed_result_and_approval(self):
        """Both function_result and function_approval_response are extracted."""
        result = Content.from_function_result(call_id="call-1", result="done")
        func_call = Content.from_function_call(
            call_id="call-2",
            name="submit",
            arguments={},
        )
        approval = Content.from_function_approval_response(
            approved=True,
            id="approval-1",
            function_call=func_call,
        )
        messages = [
            Message(role="tool", contents=[result]),
            Message(role="user", contents=[approval]),
        ]
        responses = _extract_responses_from_messages(messages)
        assert "call-1" in responses
        assert responses["call-1"] == "done"
        assert "approval-1" in responses
        assert responses["approval-1"]["approved"] is True

    def test_mixed_result_and_approval_same_message(self):
        """Both function_result and function_approval_response in the same message are extracted."""
        result = Content.from_function_result(call_id="call-1", result="done")
        func_call = Content.from_function_call(
            call_id="call-2",
            name="submit",
            arguments={},
        )
        approval = Content.from_function_approval_response(
            approved=True,
            id="approval-1",
            function_call=func_call,
        )
        messages = [Message(role="tool", contents=[result, approval])]
        responses = _extract_responses_from_messages(messages)
        assert "call-1" in responses
        assert responses["call-1"] == "done"
        assert "approval-1" in responses
        assert responses["approval-1"]["approved"] is True

    def test_text_content_skipped(self):
        """Non-result, non-approval content is ignored."""
        text = Content.from_text(text="hello")
        messages = [Message(role="user", contents=[text])]
        responses = _extract_responses_from_messages(messages)
        assert responses == {}

    def test_empty_messages(self):
        """Empty message list returns empty responses."""
        assert _extract_responses_from_messages([]) == {}


# ── Stream integration tests ──


async def test_workflow_run_approval_resume_entry_approved() -> None:
    """Approval response sent via canonical resume entry should satisfy the pending request."""

    class ApprovalExecutor(Executor):
        def __init__(self) -> None:
            super().__init__(id="approval_executor")

        @handler
        async def start(self, message: Any, ctx: WorkflowContext) -> None:
            del message
            function_call = Content.from_function_call(
                call_id="refund-call",
                name="submit_refund",
                arguments={"order_id": "12345", "amount": "$89.99"},
            )
            approval_request = Content.from_function_approval_request(id="approval-1", function_call=function_call)
            await ctx.request_info(approval_request, Content, request_id="approval-1")

        @response_handler
        async def handle_approval(self, original_request: Content, response: Content, ctx: WorkflowContext) -> None:
            del original_request
            status = "approved" if bool(response.approved) else "rejected"
            await ctx.yield_output(f"Refund {status}.")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    workflow = WorkflowBuilder(start_executor=ApprovalExecutor()).build()
    first_events = [
        event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)
    ]
    first_finished = [event for event in first_events if event.type == "RUN_FINISHED"][0]
    interrupt_payload = _interrupts_from_run_finished(first_finished)
    assert isinstance(interrupt_payload, list) and len(interrupt_payload) == 1

    interrupt_value = _interrupt_metadata_value(interrupt_payload[0])
    resumed_events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [],
                "resume": [
                    {
                        "interruptId": "approval-1",
                        "status": "resolved",
                        "payload": {
                            "type": "function_approval_response",
                            "approved": True,
                            "id": "approval-1",
                            "function_call": interrupt_value.get("function_call"),
                        },
                    }
                ],
            },
            workflow,
        )
    ]

    resumed_types = [event.type for event in resumed_events]
    assert "RUN_STARTED" in resumed_types
    assert "RUN_FINISHED" in resumed_types
    assert "RUN_ERROR" not in resumed_types
    assert "TEXT_MESSAGE_CONTENT" in resumed_types
    text_deltas = [event.delta for event in resumed_events if event.type == "TEXT_MESSAGE_CONTENT"]
    assert any("approved" in delta for delta in text_deltas)
    resumed_finished = _run_finished_dump([event for event in resumed_events if event.type == "RUN_FINISHED"][0])
    assert "outcome" not in resumed_finished


async def test_workflow_run_explicit_resume_overrides_stale_message_approval() -> None:
    """Explicit resume payloads should not be overwritten by stale function_approvals in messages."""

    class ApprovalExecutor(Executor):
        def __init__(self) -> None:
            super().__init__(id="approval_executor")

        @handler
        async def start(self, message: Any, ctx: WorkflowContext) -> None:
            del message
            function_call = Content.from_function_call(
                call_id="refund-call",
                name="submit_refund",
                arguments={"order_id": "12345", "amount": "$89.99"},
            )
            approval_request = Content.from_function_approval_request(id="approval-1", function_call=function_call)
            await ctx.request_info(approval_request, Content, request_id="approval-1")

        @response_handler
        async def handle_approval(
            self, original_request: Content, response: Content, ctx: WorkflowContext[Any, str]
        ) -> None:
            del original_request
            status = "approved" if bool(response.approved) else "rejected"
            await ctx.yield_output(f"Refund {status}.")

    workflow = WorkflowBuilder(start_executor=ApprovalExecutor()).build()
    first_events: list[Any] = [
        event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)
    ]
    first_finished_events = [event for event in first_events if event.type == "RUN_FINISHED"]
    assert len(first_finished_events) == 1
    interrupt_payload = _interrupts_from_run_finished(first_finished_events[0])
    assert len(interrupt_payload) == 1
    interrupt_value = _interrupt_metadata_value(interrupt_payload[0])

    resumed_events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": "",
                        "function_approvals": [
                            {
                                "approved": True,
                                "id": "approval-1",
                                "call_id": "refund-call",
                                "name": "submit_refund",
                                "arguments": {"order_id": "12345", "amount": "$89.99"},
                            }
                        ],
                    }
                ],
                "resume": [
                    {
                        "interruptId": "approval-1",
                        "status": "resolved",
                        "payload": {
                            "type": "function_approval_response",
                            "approved": False,
                            "id": interrupt_value.get("id", "approval-1"),
                            "function_call": interrupt_value.get("function_call"),
                        },
                    }
                ],
            },
            workflow,
        )
    ]

    assistant_text = "".join(event.delta for event in resumed_events if event.type == "TEXT_MESSAGE_CONTENT")
    assert "rejected" in assistant_text
    assert "approved" not in assistant_text


async def test_workflow_run_approval_argument_mismatch_emits_run_error() -> None:
    """Workflow approval responses must fail when function arguments change."""

    handled_responses: list[dict[str, Any]] = []

    class ApprovalExecutor(Executor):
        def __init__(self) -> None:
            super().__init__(id="approval_executor")

        @handler
        async def start(self, message: Any, ctx: WorkflowContext) -> None:
            del message
            function_call = Content.from_function_call(
                call_id="refund-call",
                name="submit_refund",
                arguments={"order_id": "12345", "amount": "$89.99"},
            )
            approval_request = Content.from_function_approval_request(id="approval-1", function_call=function_call)
            await ctx.request_info(approval_request, Content, request_id="approval-1")

        @response_handler
        async def handle_approval(self, original_request: Content, response: Content, ctx: WorkflowContext) -> None:
            del original_request
            if response.function_call is not None:
                handled_responses.append(response.function_call.parse_arguments() or {})
            await ctx.yield_output("handled")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    workflow = WorkflowBuilder(start_executor=ApprovalExecutor()).build()
    first_events = [
        event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)
    ]
    first_finished = [event for event in first_events if event.type == "RUN_FINISHED"][0]
    interrupt_payload = _interrupts_from_run_finished(first_finished)
    assert isinstance(interrupt_payload, list) and len(interrupt_payload) == 1
    interrupt_value = _interrupt_metadata_value(interrupt_payload[0])
    mismatched_function_call = dict(cast(dict[str, Any], interrupt_value["function_call"]))
    mismatched_function_call["arguments"] = {"order_id": "99999", "amount": "$1000.00"}

    resumed_events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [],
                "resume": [
                    {
                        "interruptId": "approval-1",
                        "status": "resolved",
                        "payload": {
                            "type": "function_approval_response",
                            "approved": True,
                            "id": "approval-1",
                            "function_call": mismatched_function_call,
                        },
                    }
                ],
            },
            workflow,
        )
    ]

    assert handled_responses == []
    resumed_types = [event.type for event in resumed_events]
    assert resumed_types == ["RUN_STARTED", "RUN_ERROR"]
    run_error = [event for event in resumed_events if event.type == "RUN_ERROR"][0]
    assert run_error.code == "WORKFLOW_RESUME_INVALID_RESPONSE"


async def test_workflow_run_approval_resume_entry_denied() -> None:
    """Denied approval response sent via canonical resume entry should satisfy the pending request."""

    class ApprovalExecutor(Executor):
        def __init__(self) -> None:
            super().__init__(id="approval_executor")

        @handler
        async def start(self, message: Any, ctx: WorkflowContext) -> None:
            del message
            function_call = Content.from_function_call(
                call_id="delete-call",
                name="delete_record",
                arguments={"record_id": "abc"},
            )
            approval_request = Content.from_function_approval_request(id="deny-1", function_call=function_call)
            await ctx.request_info(approval_request, Content, request_id="deny-1")

        @response_handler
        async def handle_approval(self, original_request: Content, response: Content, ctx: WorkflowContext) -> None:
            del original_request
            status = "approved" if bool(response.approved) else "rejected"
            await ctx.yield_output(f"Delete {status}.")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    workflow = WorkflowBuilder(start_executor=ApprovalExecutor()).build()
    first_events = [
        event async for event in run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, workflow)
    ]
    first_finished = [event for event in first_events if event.type == "RUN_FINISHED"][0]
    interrupt_payload = _interrupts_from_run_finished(first_finished)
    assert isinstance(interrupt_payload, list) and len(interrupt_payload) == 1
    interrupt_value = _interrupt_metadata_value(interrupt_payload[0])

    resumed_events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [],
                "resume": [
                    {
                        "interruptId": "deny-1",
                        "status": "resolved",
                        "payload": {
                            "type": "function_approval_response",
                            "approved": False,
                            "id": "deny-1",
                            "function_call": interrupt_value.get("function_call"),
                        },
                    }
                ],
            },
            workflow,
        )
    ]

    resumed_types = [event.type for event in resumed_events]
    assert "RUN_STARTED" in resumed_types
    assert "RUN_FINISHED" in resumed_types
    assert "RUN_ERROR" not in resumed_types
    assert "TEXT_MESSAGE_CONTENT" in resumed_types
    text_deltas = [event.delta for event in resumed_events if event.type == "TEXT_MESSAGE_CONTENT"]
    assert any("rejected" in delta for delta in text_deltas)
    resumed_finished = _run_finished_dump([event for event in resumed_events if event.type == "RUN_FINISHED"][0])
    assert "outcome" not in resumed_finished


async def test_workflow_run_available_interrupts_logged():
    """available_interrupts in input data should be logged without errors."""

    @executor(id="noop")
    async def noop(message: Any, ctx: WorkflowContext) -> None:
        pass

    workflow = WorkflowBuilder(start_executor=noop).build()
    input_data = {
        "messages": [{"role": "user", "content": "go"}],
        "available_interrupts": [{"id": "req_1", "type": "request_info"}],
    }

    events = [event async for event in run_workflow_stream(input_data, workflow)]
    event_types = [event.type for event in events]
    assert "RUN_STARTED" in event_types
    assert "RUN_FINISHED" in event_types
    assert "RUN_ERROR" not in event_types


@pytest.mark.parametrize("close_on_error", [False, True])
async def test_workflow_run_failed_event(close_on_error: bool, caplog: pytest.LogCaptureFixture) -> None:
    """Structured failures preserve their code and log details only server-side."""
    private_detail = "SYNTHETIC_FAILURE_MESSAGE"
    details = WorkflowErrorDetails(
        message=private_detail,
        error_type="TestError",
        traceback="SYNTHETIC_FAILURE_TRACEBACK",
        extra={"response": "SYNTHETIC_FAILURE_EXTRA"},
    )
    caplog.set_level(logging.ERROR, logger="agent_framework_ag_ui._workflow_run")

    class FailingWorkflow:
        def run(self, **kwargs: Any) -> AsyncIterator[WorkflowEvent]:
            async def _stream() -> AsyncIterator[WorkflowEvent]:
                yield WorkflowEvent("started")
                yield WorkflowEvent.failed(details)

            return _stream()

    events: list[Any] = []
    async with aclosing(
        run_workflow_stream({"messages": [{"role": "user", "content": "go"}]}, cast(Any, FailingWorkflow()))
    ) as stream:
        async for event in stream:
            events.append(event)
            if close_on_error and event.type == "RUN_ERROR":
                break

    event_types = [event.type for event in events]
    assert event_types == ["RUN_STARTED", "RUN_ERROR"]
    error_event = next(e for e in events if e.type == "RUN_ERROR")
    assert error_event.message == "Workflow execution failed."
    assert error_event.code == "TestError"
    wire = "\n".join(event.model_dump_json(by_alias=True, exclude_none=True) for event in events)
    assert private_detail not in wire
    assert "SYNTHETIC_FAILURE_TRACEBACK" not in wire
    assert "SYNTHETIC_FAILURE_EXTRA" not in wire
    assert private_detail in caplog.text
    assert "SYNTHETIC_FAILURE_TRACEBACK" in caplog.text
    assert "SYNTHETIC_FAILURE_EXTRA" not in caplog.text
    assert sum(record.name == "agent_framework_ag_ui._workflow_run" for record in caplog.records) == 1


async def test_workflow_run_status_enum_state():
    """Status events with enum-like state should be handled."""

    class WorkflowState(Enum):
        IDLE = "idle"

    class StatusWorkflow:
        def run(self, **kwargs: Any):
            async def _stream():
                yield SimpleNamespace(type="started")
                yield SimpleNamespace(type="status", state=WorkflowState.IDLE)

            return _stream()

    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]}, cast(Any, StatusWorkflow())
        )
    ]

    event_types = [event.type for event in events]
    assert "RUN_STARTED" in event_types
    assert "RUN_FINISHED" in event_types


@pytest.mark.parametrize("terminal_type", ["executor_completed", "executor_failed"])
async def test_executor_activity_ids_are_scoped_to_run(terminal_type: str) -> None:
    """Progress replaces its own activity, without overwriting a previous run."""

    class ActivityWorkflow:
        def run(self, **kwargs: Any) -> AsyncIterator[Any]:
            async def stream() -> AsyncIterator[Any]:
                for executor_id in ("researcher", "writer"):
                    yield SimpleNamespace(type="executor_invoked", executor_id=executor_id, data=None)
                    yield SimpleNamespace(type=terminal_type, executor_id=executor_id, data=None)

            return stream()

    activities_by_run: list[list[Any]] = []
    for run_id in ("first-run", "second-run"):
        events = [
            event
            async for event in run_workflow_stream(
                {
                    "thread_id": "same-thread",
                    "run_id": run_id,
                    "messages": [{"role": "user", "content": "go"}],
                },
                cast(Any, ActivityWorkflow()),
            )
        ]
        activities = [event for event in events if isinstance(event, ActivitySnapshotEvent)]
        assert len(activities) == 4
        assert activities[0].message_id == activities[1].message_id
        assert activities[2].message_id == activities[3].message_id
        assert activities[0].message_id != activities[2].message_id
        assert [event.content["executor_id"] for event in activities] == [
            "researcher",
            "researcher",
            "writer",
            "writer",
        ]
        activities_by_run.append(activities)

    assert {event.message_id for event in activities_by_run[0]}.isdisjoint(
        event.message_id for event in activities_by_run[1]
    )


async def test_executor_activity_content_is_id_and_status() -> None:
    """Executor activity content carries the executor id and status, not event data."""

    class ActivityWorkflow:
        def run(self, **kwargs: Any) -> AsyncIterator[Any]:
            async def stream() -> AsyncIterator[Any]:
                for executor_id in ("first", "second"):
                    yield SimpleNamespace(type="executor_invoked", executor_id=executor_id, data=["message for second"])
                    yield SimpleNamespace(type="executor_completed", executor_id=executor_id, data=["first result"])

            return stream()

    events = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]}, cast(Any, ActivityWorkflow())
        )
    ]

    activities = [event for event in events if isinstance(event, ActivitySnapshotEvent)]
    assert [event.content for event in activities] == [
        {"executor_id": "first", "status": "in_progress"},
        {"executor_id": "first", "status": "completed"},
        {"executor_id": "second", "status": "in_progress"},
        {"executor_id": "second", "status": "completed"},
    ]


async def test_executor_activity_ids_do_not_collide_with_delimiters() -> None:
    """Unrestricted run and executor IDs must not alias another pair."""

    class ActivityWorkflow:
        def __init__(self, executor_id: str) -> None:
            self.executor_id = executor_id

        def run(self, **kwargs: Any) -> AsyncIterator[Any]:
            async def stream() -> AsyncIterator[Any]:
                yield SimpleNamespace(type="executor_invoked", executor_id=self.executor_id, data=None)

            return stream()

    message_ids: list[str] = []
    for run_id, executor_id in (("a", "b:executor:c"), ("a:executor:b", "c")):
        events = [
            event
            async for event in run_workflow_stream(
                {"thread_id": "same-thread", "run_id": run_id, "messages": [{"role": "user", "content": "go"}]},
                cast(Any, ActivityWorkflow(executor_id)),
            )
        ]
        activities = [event for event in events if isinstance(event, ActivitySnapshotEvent)]
        assert len(activities) == 1
        message_ids.append(activities[0].message_id)

    assert message_ids[0] != message_ids[1]


async def test_workflow_run_executor_invoked_drains_text():
    """executor_invoked should drain any open text message."""

    class ExecutorWorkflow:
        def run(self, **kwargs: Any):
            async def _stream():
                yield SimpleNamespace(type="started")
                yield SimpleNamespace(type="output", data="Hello world")
                yield SimpleNamespace(type="executor_invoked", executor_id="agent_1", data=None)
                yield SimpleNamespace(type="executor_completed", executor_id="agent_1", data=None)

            return _stream()

    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]}, cast(Any, ExecutorWorkflow())
        )
    ]

    # Text should end before executor step starts
    text_end_idx = next(i for i, e in enumerate(events) if e.type == "TEXT_MESSAGE_END")
    step_start_idx = next(i for i, e in enumerate(events) if e.type == "STEP_STARTED")
    assert text_end_idx < step_start_idx


@pytest.mark.parametrize("emit_failed", [False, True])
async def test_workflow_run_executor_failed_event(emit_failed: bool, caplog: pytest.LogCaptureFixture) -> None:
    """Executor failure activity must not bypass public error sanitization."""
    details = WorkflowErrorDetails(
        message="SYNTHETIC_EXECUTOR_MESSAGE",
        error_type="TestError",
        traceback="SYNTHETIC_EXECUTOR_TRACEBACK",
        extra={"response": "SYNTHETIC_EXECUTOR_EXTRA"},
        executor_id="agent_1",
    )
    caplog.set_level(logging.ERROR, logger="agent_framework_ag_ui._workflow_run")

    class ExecutorFailWorkflow:
        def run(self, **kwargs: Any) -> AsyncIterator[WorkflowEvent]:
            async def _stream() -> AsyncIterator[WorkflowEvent]:
                yield WorkflowEvent("started")
                yield WorkflowEvent.executor_failed("agent_1", details)
                if emit_failed:
                    yield WorkflowEvent.failed(details)

            return _stream()

    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]}, cast(Any, ExecutorFailWorkflow())
        )
    ]

    activity = [e for e in events if e.type == "ACTIVITY_SNAPSHOT"]
    assert len(activity) == 1
    assert activity[0].content["status"] == "failed"
    assert activity[0].content["executor_id"] == "agent_1"
    assert activity[0].content["details"] == {
        "message": "Workflow execution failed.",
        "error_type": "TestError",
    }
    if emit_failed:
        assert events[-1].type == "RUN_ERROR"
        assert sum(event.type == "RUN_ERROR" for event in events) == 1
        assert not any(event.type == "RUN_FINISHED" for event in events)
    else:
        assert events[-1].type == "RUN_FINISHED"
        assert not any(event.type == "RUN_ERROR" for event in events)
    activity_wire = activity[0].model_dump_json(by_alias=True, exclude_none=True)
    assert "SYNTHETIC_EXECUTOR_MESSAGE" not in activity_wire
    assert "SYNTHETIC_EXECUTOR_TRACEBACK" not in activity_wire
    assert "SYNTHETIC_EXECUTOR_EXTRA" not in activity_wire
    assert details.message in caplog.text
    assert "SYNTHETIC_EXECUTOR_TRACEBACK" in caplog.text
    assert "SYNTHETIC_EXECUTOR_EXTRA" not in caplog.text
    assert sum(record.name == "agent_framework_ag_ui._workflow_run" for record in caplog.records) == 1
    assert details.message == "SYNTHETIC_EXECUTOR_MESSAGE"
    assert details.extra == {"response": "SYNTHETIC_EXECUTOR_EXTRA"}


async def test_workflow_run_list_base_event_output():
    """Workflow yielding list of BaseEvent objects should emit each."""

    class ListEventWorkflow:
        def run(self, **kwargs: Any):
            async def _stream():
                yield SimpleNamespace(type="started")
                yield SimpleNamespace(
                    type="output",
                    data=[
                        StateSnapshotEvent(type=EventType.STATE_SNAPSHOT, snapshot={"a": 1}),
                        StateSnapshotEvent(type=EventType.STATE_SNAPSHOT, snapshot={"b": 2}),
                    ],
                )

            return _stream()

    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]}, cast(Any, ListEventWorkflow())
        )
    ]

    snapshots = [e for e in events if e.type == "STATE_SNAPSHOT"]
    assert len(snapshots) == 2
    assert snapshots[0].snapshot == {"a": 1}
    assert snapshots[1].snapshot == {"b": 2}


async def test_workflow_run_late_run_started():
    """If no events emitted, RUN_STARTED still emitted at end."""

    class EmptyWorkflow:
        def run(self, **kwargs: Any):
            async def _stream():
                return
                yield  # pragma: no cover

            return _stream()

    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]}, cast(Any, EmptyWorkflow())
        )
    ]

    assert events[0].type == "RUN_STARTED"
    assert events[-1].type == "RUN_FINISHED"


async def test_workflow_run_last_assistant_text_update():
    """Text outputs update last_assistant_text for dedup tracking."""

    class DualTextWorkflow:
        def run(self, **kwargs: Any):
            async def _stream():
                yield SimpleNamespace(type="started")
                yield SimpleNamespace(type="output", data="First text")
                yield SimpleNamespace(type="output", data="Second text")

            return _stream()

    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]}, cast(Any, DualTextWorkflow())
        )
    ]

    text_deltas = [e.delta for e in events if e.type == "TEXT_MESSAGE_CONTENT"]
    assert "First text" in text_deltas
    assert "Second text" in text_deltas


async def test_workflow_run_superstep_events():
    """superstep_started/completed emit Step events with iteration."""

    class SuperstepWorkflow:
        def run(self, **kwargs: Any):
            async def _stream():
                yield SimpleNamespace(type="started")
                yield SimpleNamespace(type="superstep_started", iteration=1)
                yield SimpleNamespace(type="superstep_completed", iteration=1)

            return _stream()

    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]}, cast(Any, SuperstepWorkflow())
        )
    ]

    step_started = [e for e in events if e.type == "STEP_STARTED"]
    step_finished = [e for e in events if e.type == "STEP_FINISHED"]
    assert len(step_started) == 1
    assert step_started[0].step_name == "superstep:1"
    assert len(step_finished) == 1
    assert step_finished[0].step_name == "superstep:1"


async def test_workflow_run_non_terminal_status_emits_custom():
    """Non-terminal status events emit custom events."""

    class StatusWorkflow:
        def run(self, **kwargs: Any):
            async def _stream():
                yield SimpleNamespace(type="started")
                yield SimpleNamespace(type="status", state="running")

            return _stream()

    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "go"}]}, cast(Any, StatusWorkflow())
        )
    ]

    custom = [e for e in events if e.type == "CUSTOM" and e.name == "status"]
    assert len(custom) == 1
    assert custom[0].value == {"state": "running"}


async def test_workflow_run_passes_forwarded_props_as_function_invocation_kwargs() -> None:
    """forwarded_props from input_data is forwarded to workflow.run() via function_invocation_kwargs."""

    class CapturingWorkflow:
        def __init__(self) -> None:
            self.captured_kwargs: dict[str, Any] = {}

        def run(self, **kwargs: Any):
            self.captured_kwargs = dict(kwargs)

            async def _stream():
                yield SimpleNamespace(type="started")

            return _stream()

    workflow = CapturingWorkflow()
    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "forwarded_props": {"custom_flag": True, "source": "copilotkit"},
            },
            cast(Any, workflow),
        )
    ]

    event_types = [event.type for event in events]
    assert "RUN_STARTED" in event_types
    assert "RUN_FINISHED" in event_types

    assert workflow.captured_kwargs["stream"] is True
    assert "function_invocation_kwargs" in workflow.captured_kwargs
    assert workflow.captured_kwargs["function_invocation_kwargs"] == {
        "forwarded_props": {"custom_flag": True, "source": "copilotkit"},
    }


async def test_workflow_run_omits_function_invocation_kwargs_when_no_forwarded_props() -> None:
    """function_invocation_kwargs is not passed when forwarded_props is absent."""

    class CapturingWorkflow:
        def __init__(self) -> None:
            self.captured_kwargs: dict[str, Any] = {}

        def run(self, **kwargs: Any):
            self.captured_kwargs = dict(kwargs)

            async def _stream():
                yield SimpleNamespace(type="started")

            return _stream()

    workflow = CapturingWorkflow()
    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {"messages": [{"role": "user", "content": "hello"}]},
            cast(Any, workflow),
        )
    ]

    event_types = [event.type for event in events]
    assert "RUN_STARTED" in event_types
    assert workflow.captured_kwargs["stream"] is True
    assert "function_invocation_kwargs" not in workflow.captured_kwargs


async def test_workflow_run_accepts_camel_case_forwarded_props() -> None:
    """forwardedProps (camelCase) is accepted as an alternative key."""

    class CapturingWorkflow:
        def __init__(self) -> None:
            self.captured_kwargs: dict[str, Any] = {}

        def run(self, **kwargs: Any):
            self.captured_kwargs = dict(kwargs)

            async def _stream():
                yield SimpleNamespace(type="started")

            return _stream()

    workflow = CapturingWorkflow()
    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "forwardedProps": {"source": "frontend"},
            },
            cast(Any, workflow),
        )
    ]

    event_types = [event.type for event in events]
    assert "RUN_STARTED" in event_types

    assert workflow.captured_kwargs["stream"] is True
    assert "function_invocation_kwargs" in workflow.captured_kwargs
    assert workflow.captured_kwargs["function_invocation_kwargs"] == {
        "forwarded_props": {"source": "frontend"},
    }


async def test_workflow_run_passes_empty_dict_forwarded_props() -> None:
    """An empty dict forwarded_props={} should still be forwarded (not dropped by truthiness)."""

    class CapturingWorkflow:
        def __init__(self) -> None:
            self.captured_kwargs: dict[str, Any] = {}

        def run(self, **kwargs: Any):
            self.captured_kwargs = dict(kwargs)

            async def _stream():
                yield SimpleNamespace(type="started")

            return _stream()

    workflow = CapturingWorkflow()
    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "forwarded_props": {},
            },
            cast(Any, workflow),
        )
    ]

    event_types = [event.type for event in events]
    assert "RUN_STARTED" in event_types
    assert "RUN_FINISHED" in event_types

    assert workflow.captured_kwargs["stream"] is True
    assert "function_invocation_kwargs" in workflow.captured_kwargs
    assert workflow.captured_kwargs["function_invocation_kwargs"] == {
        "forwarded_props": {},
    }


async def test_workflow_run_stream_true_always_passed() -> None:
    """stream=True is always passed to workflow.run()."""

    class CapturingWorkflow:
        def __init__(self) -> None:
            self.captured_kwargs: dict[str, Any] = {}

        def run(self, **kwargs: Any):
            self.captured_kwargs = dict(kwargs)

            async def _stream():
                yield SimpleNamespace(type="started")

            return _stream()

    workflow = CapturingWorkflow()
    _ = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "forwarded_props": {"key": "val"},
            },
            cast(Any, workflow),
        )
    ]

    assert workflow.captured_kwargs["stream"] is True


async def test_workflow_run_drops_fwd_kwargs_when_run_lacks_param() -> None:
    """function_invocation_kwargs is silently dropped if workflow.run() does not accept it."""

    class StrictWorkflow:
        def __init__(self) -> None:
            self.captured_kwargs: dict[str, Any] = {}

        def run(self, *, message: Any = None, responses: Any = None, stream: bool = False):
            self.captured_kwargs = {"message": message, "responses": responses, "stream": stream}

            async def _stream():
                yield SimpleNamespace(type="started")

            return _stream()

    workflow = StrictWorkflow()
    events: list[Any] = [
        event
        async for event in run_workflow_stream(
            {
                "messages": [{"role": "user", "content": "hello"}],
                "forwarded_props": {"custom": True},
            },
            cast(Any, workflow),
        )
    ]

    event_types = [event.type for event in events]
    assert "RUN_STARTED" in event_types
    assert "RUN_FINISHED" in event_types
    # No TypeError raised, and function_invocation_kwargs was not passed
    assert "function_invocation_kwargs" not in workflow.captured_kwargs
