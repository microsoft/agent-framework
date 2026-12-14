# Copyright (c) Microsoft. All rights reserved.

"""Reusable offline test helpers for web-search citations."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal

import httpx2 as httpx
from agent_framework import (
    AgentResponse,
    AgentResponseUpdate,
    Annotation,
    Content,
    Executor,
    Message,
    Workflow,
    WorkflowBuilder,
    WorkflowContext,
    WorkflowEvent,
    handler,
    response_handler,
)
from agent_framework_foundry_hosting._workflows_shared import HostedWorkflowRun
from azure.ai.agentserver.responses.models import Item
from httpx import Response

from agent_framework_foundry_hosting_responses._responses_shared import _SignalledIterator

from .toolbox_approval_helpers import (  # pyrefly: ignore[missing-import] - pytest's importlib namespace
    ToolboxApprovalServer,
)

_PYTHON_SOURCE_URL = "https://www.python.org/downloads/release/python-31315/"
_DOCS_SOURCE_URL = "https://docs.python.org/3/whatsnew/3.13.html"
_NATIVE_SEARCH_QUERY = "kestrel"
_NATIVE_SEARCH_RESULT = {"file_id": "file_1", "filename": "notes.txt", "score": 0.9, "text": "Result"}


class _SplitNativeSearchExecutor(Executor):
    """Emit a native search call and its result in separate workflow supersteps."""

    def __init__(
        self,
        tool_name: Literal["file_search", "web_search"],
        *,
        structured: bool = False,
        unmatched: bool = False,
        fail_after_call: bool = False,
        effects: list[int] | None = None,
        result_gate: asyncio.Event | None = None,
    ) -> None:
        super().__init__("split-native-search")
        self.tool_name = tool_name
        self.structured = structured
        self.unmatched = unmatched
        self.fail_after_call = fail_after_call
        self.effects = effects
        self.result_gate = result_gate

    @handler
    async def run(self, step: int, ctx: WorkflowContext[int, Any]) -> None:
        if not step and self.result_gate is not None:
            await self.result_gate.wait()
        if self.effects is not None:
            self.effects.append(step)
        call_id = ("fs_" if self.tool_name == "file_search" else "ws_") + "a" * 48
        action = {"type": "search", "query": _NATIVE_SEARCH_QUERY}
        if step:
            arguments = {"queries": [_NATIVE_SEARCH_QUERY]} if self.tool_name == "file_search" else action
            call = Content.from_search_tool_call(
                call_id, tool_name=self.tool_name, arguments=arguments, status="in_progress"
            )
            await ctx.yield_output(Message("assistant", [call]))
            if self.structured:
                await ctx.yield_output({"progress": "searching"})
            if not self.unmatched:
                await ctx.send_message(0)
        else:
            if self.fail_after_call:
                await ctx.yield_output(Message("assistant", [Content.from_text("uncommitted output")]))
                raise RuntimeError("The search result superstep failed.")
            result: dict[str, Any] = (
                {"results": [_NATIVE_SEARCH_RESULT]} if self.tool_name == "file_search" else {"action": action}
            )
            content = Content.from_search_tool_result(
                call_id, tool_name=self.tool_name, result=result, status="completed"
            )
            await ctx.yield_output(Message("assistant", [content]))


def _native_search_workflow(
    tool_name: Literal["file_search", "web_search"],
    *,
    structured: bool = False,
    unmatched: bool = False,
    fail_after_call: bool = False,
    effects: list[int] | None = None,
    result_gate: asyncio.Event | None = None,
) -> Workflow:
    executor = _SplitNativeSearchExecutor(
        tool_name,
        structured=structured,
        unmatched=unmatched,
        fail_after_call=fail_after_call,
        effects=effects,
        result_gate=result_gate,
    )
    return WorkflowBuilder(name="native-search", start_executor=executor).add_edge(executor, executor).build()


def _native_search_provider_transport(
    requests: list[dict[str, Any]],
    item: Mapping[str, Any],
    *,
    response_factory: Callable[..., Any] = httpx.Response,
) -> Callable[[Any], Any]:
    """Serve one search response, then an empty follow-up, while recording provider requests."""

    def handle(request: Any) -> Any:
        requests.append(json.loads(request.content))
        payload = requests[-1]
        if payload.get("store") is False and any(
            item.get("type") == "file_search_call" and item.get("results") is None for item in payload["input"]
        ):
            return response_factory(
                400,
                json={
                    "error": {
                        "message": "Search item not found. Items are not persisted when store is set to false.",
                        "type": "invalid_request_error",
                    }
                },
            )
        events: list[dict[str, Any]] = []
        if len(requests) == 1:
            added = dict(item)
            added["status"] = "in_progress"
            if added["type"] == "file_search_call":
                added["queries"] = []
                added.pop("results", None)
            else:
                added["action"] = {"type": "search"}
            events.extend([
                {"type": "response.output_item.added", "sequence_number": 1, "output_index": 0, "item": added},
                {"type": "response.output_item.done", "sequence_number": 2, "output_index": 0, "item": dict(item)},
            ])
        response = {
            "id": f"resp_inner_{len(requests)}",
            "object": "response",
            "created_at": 0,
            "model": "test-model",
            "status": "completed",
            "output": [dict(item)] if len(requests) == 1 else [],
        }
        events.append({"type": "response.completed", "sequence_number": 3, "response": response})
        body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        return response_factory(200, headers={"content-type": "text/event-stream"}, text=body)

    return handle


class _ToolResultServer(ToolboxApprovalServer):
    """Offline Toolbox server whose ``tools/call`` response is configurable per test."""

    def __init__(self) -> None:
        super().__init__()
        self.call_result: dict[str, Any] = {}

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            payload = json.loads(request.content)
            if payload.get("method") == "tools/call" and "id" in payload:
                self.calls.append(payload["params"])
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": self.call_result})
        return await super().handle(request)


class _CitationWorkflowExecutor(Executor):
    """Emit a cited tool result before the final answer in a later superstep."""

    def __init__(
        self,
        started: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
        stopped: asyncio.Event | None = None,
        *,
        final_text: str | None = "Final answer",
    ) -> None:
        super().__init__("citation-workflow")
        self.started = started
        self.release = release
        self.stopped = stopped
        self.final_text = final_text

    @handler
    async def run(self, step: int, ctx: WorkflowContext[int, Message]) -> None:
        if step:
            await ctx.yield_output(Message("tool", [_web_search_result("call_1")]))
            await ctx.yield_output(Message("assistant", "Checking."))
            await ctx.send_message(0)
            return
        if self.started is not None:
            self.started.set()
        try:
            if self.release is not None:
                await self.release.wait()
        finally:
            if self.stopped is not None:
                self.stopped.set()
        if self.final_text is not None:
            await ctx.yield_output(Message("assistant", self.final_text))


class _TextThenStructuredExecutor(Executor):
    def __init__(self) -> None:
        super().__init__("text-then-structured")

    @handler
    async def run(self, message: str, ctx: WorkflowContext[str, Message | dict[str, str]]) -> None:
        await ctx.yield_output(Message("tool", [_web_search_result("call_1")]))
        await ctx.yield_output(Message("assistant", "Final answer"))
        await ctx.yield_output({"result": "complete"})


class _PausedCitationExecutor(Executor):
    def __init__(self, *, approval: bool = False, sources: Literal["normal", "many", "large"] = "normal") -> None:
        super().__init__("paused-citation")
        self.approval = approval
        self.sources = sources

    @handler
    async def run(self, message: str, ctx: WorkflowContext[str, Message]) -> None:
        if message == "cited":
            result = _web_search_result("call_1")
            if self.sources != "normal":
                count, title = (110, "Source") if self.sources == "many" else (5, "T" * 20_000)
                result = Content.from_function_result(
                    "call_1",
                    result=[
                        Content.from_text(
                            "Search result",
                            annotations=[
                                Annotation(type="citation", url=f"https://example.test/{index}", title=title)
                                for index in range(count)
                            ],
                        )
                    ],
                )
            await ctx.yield_output(Message("tool", [result]))
        await ctx.yield_output(Message("assistant", "Checking."))
        if self.approval:
            call = Content.from_function_call("continue-call", "continue", arguments={})
            await ctx.request_info(
                Content.from_function_approval_request("continue", call), Content, request_id="continue"
            )
        else:
            await ctx.request_info("Continue?", bool, request_id="continue")

    @response_handler
    async def continue_request(self, request: str, response: bool, ctx: WorkflowContext[str, Message]) -> None:
        await ctx.yield_output(Message("assistant", "Final answer" if response else "Stopped"))

    @response_handler
    async def continue_approval(self, request: Content, response: Content, ctx: WorkflowContext[str, Message]) -> None:
        await ctx.yield_output(Message("assistant", "Final answer" if response.approved else "Stopped"))


def _read_citation_response(response: Response, *, stream: bool) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    assert response.status_code == 200, response.text
    if not stream:
        return response.json(), []
    events = [
        json.loads(line[5:].strip())
        for line in response.text.splitlines()
        if line.startswith("data:") and line[5:].strip() != "[DONE]"
    ]
    result = next(event["response"] for event in events if event["type"] in ("response.completed", "response.failed"))
    return result, events


def _citation_reply(response: Mapping[str, Any], *, approval: bool) -> list[Item]:
    if approval:
        item = next(item for item in response["output"] if item["type"] == "mcp_approval_request")
        return [{"type": "mcp_approval_response", "approval_request_id": item["id"], "approve": True}]
    item = next(item for item in response["output"] if item["type"] == "function_call")
    return [{"type": "function_call_output", "call_id": item["call_id"], "output": "true"}]


class _OrderedCitationExecutor(Executor):
    def __init__(
        self,
        role: Literal["start", "final", "intermediate"],
        gate: asyncio.Event,
        *,
        output_first: bool,
        output_shape: Literal["message", "chunked", "compound", "empty_part"],
    ) -> None:
        super().__init__(role)
        self.role = role
        self.gate = gate
        self.output_first = output_first
        self.output_shape = output_shape

    @handler
    async def run(self, step: int, ctx: WorkflowContext[int, Message | AgentResponse | AgentResponseUpdate]) -> None:
        if self.role == "start":
            await ctx.send_message(step)
            return
        first = (self.role == "final") == self.output_first
        if not first:
            await self.gate.wait()
        if self.role == "final":
            if self.output_shape == "chunked":
                await ctx.yield_output(AgentResponseUpdate(contents=[Content.from_text("Final ")], message_id="final"))
                await ctx.yield_output(AgentResponseUpdate(contents=[Content.from_text("answer")], message_id="final"))
            elif self.output_shape == "compound":
                await ctx.yield_output(
                    AgentResponse(
                        messages=[
                            Message("assistant", "Final answer"),
                            Message("tool", [_web_search_result("output_call")]),
                        ]
                    )
                )
            elif self.output_shape == "empty_part":
                await ctx.yield_output(Message("assistant", [Content.from_text("Final answer"), Content.from_text("")]))
            else:
                await ctx.yield_output(Message("assistant", "Final answer"))
        else:
            await ctx.yield_output(Message("tool", [_web_search_result("call_1")]))
            await ctx.yield_output(Message("assistant", "Checking."))
        if first:
            self.gate.set()


def _ordered_citation_workflow(
    *, output_first: bool, output_shape: Literal["message", "chunked", "compound", "empty_part"]
) -> Workflow:
    gate = asyncio.Event()
    start = _OrderedCitationExecutor("start", gate, output_first=output_first, output_shape=output_shape)
    final = _OrderedCitationExecutor("final", gate, output_first=output_first, output_shape=output_shape)
    intermediate = _OrderedCitationExecutor("intermediate", gate, output_first=output_first, output_shape=output_shape)
    return (
        WorkflowBuilder(
            name="ordered-citations",
            start_executor=start,
            output_from=[final],
            intermediate_output_from=[intermediate],
        )
        .add_edge(start, final)
        .add_edge(start, intermediate)
        .build()
    )


class _RecoverableCitationExecutor(Executor):
    def __init__(self, effects: list[int], final_gate: asyncio.Event) -> None:
        super().__init__("recoverable-citation")
        self.effects = effects
        self.final_gate = final_gate

    @handler
    async def run(self, step: int, ctx: WorkflowContext[int, Message]) -> None:
        if step == 0:
            await self.final_gate.wait()
        self.effects.append(step)
        await ctx.yield_output(Message("tool", [_web_search_result(f"call_{step}")]))
        await ctx.yield_output(Message("assistant", f"Step {step}"))
        if step:
            await ctx.send_message(step - 1)


def _recoverable_citation_workflow(effects: list[int], final_gate: asyncio.Event) -> Workflow:
    executor = _RecoverableCitationExecutor(effects, final_gate)
    return WorkflowBuilder(name="recoverable-citations", start_executor=executor).add_edge(executor, executor).build()


def _interrupt_after_workflow_event(
    *,
    event_type: str = "superstep_completed",
    signal: asyncio.Event | None = None,
    failure: BaseException | None = None,
) -> Callable[[_SignalledIterator[WorkflowEvent[Any]]], Awaitable[WorkflowEvent[Any]]]:
    original = _SignalledIterator.__anext__
    armed = False

    async def next_event(iterator: _SignalledIterator[WorkflowEvent[Any]]) -> WorkflowEvent[Any]:
        nonlocal armed
        if armed and failure is not None:
            raise failure
        event: WorkflowEvent[Any] = await original(iterator)
        if event.type == event_type:
            armed = True
            if signal is not None:
                signal.set()
        return event

    return next_event


def _record_workflow_stages(records: list[Mapping[str, Any]]) -> Callable[..., Awaitable[None]]:
    original = HostedWorkflowRun.stage

    async def stage(run: HostedWorkflowRun, snapshot: Mapping[str, Any], **kwargs: Any) -> None:
        await original(run, snapshot, **kwargs)
        records.append(snapshot)

    return stage


def _gate_workflow_stage(started: asyncio.Event, release: asyncio.Event) -> Callable[..., Awaitable[None]]:
    original = HostedWorkflowRun.stage

    async def stage(run: HostedWorkflowRun, snapshot: Mapping[str, Any], **kwargs: Any) -> None:
        if snapshot.get("output") and not started.is_set():
            started.set()
            await release.wait()
        await original(run, snapshot, **kwargs)

    return stage


def _fail_after_workflow_stage(attempts: list[Mapping[str, Any]]) -> Callable[..., Awaitable[None]]:
    original = HostedWorkflowRun.stage

    async def stage(run: HostedWorkflowRun, snapshot: Mapping[str, Any], **kwargs: Any) -> None:
        await original(run, snapshot, **kwargs)
        if snapshot.get("output"):
            attempts.append(snapshot)
            raise RuntimeError("The pair was saved before the stage failed.")

    return stage


async def _collect_workflow_events(
    server: Any,
    request: Any,
    context: Any,
    cancellation: asyncio.Event,
) -> list[Any]:
    return [event async for event in server._run_workflow(request, context, cancellation)]


def _web_search_result(call_id: str) -> Content:
    """Build a search result with duplicate URLs and non-web citations for response-host tests."""
    return Content.from_function_result(
        call_id,
        result=[
            Content.from_text(
                "Python 3.13.15 is the latest release.",
                annotations=[
                    _url_citation(),
                    Annotation(type="citation", url=_DOCS_SOURCE_URL, title="What's New"),
                ],
            ),
            Content.from_text(
                '{"annotations": []}',
                annotations=[
                    Annotation(type="citation", url=_PYTHON_SOURCE_URL, title="Duplicate title"),
                    Annotation(type="citation", url="javascript:alert(1)", title="Unsafe"),
                    Annotation(type="citation", url="notes.txt", file_id="file_123", title="File"),
                ],
            ),
        ],
    )


def _expected_source_citations(text: str) -> list[dict[str, Any]]:
    """Return the zero-length end-of-text citations expected for ``_web_search_result``."""
    return [
        _expected_url_citation(start_index=len(text), end_index=len(text)),
        _expected_url_citation(url=_DOCS_SOURCE_URL, title="What's New", start_index=len(text), end_index=len(text)),
    ]


def _web_search_citation_updates(answer: str) -> list[AgentResponseUpdate]:
    return [
        AgentResponseUpdate(
            contents=[Content.from_function_call("call_1", "web_search", arguments={})],
            role="assistant",
            message_id="msg_call",
        ),
        AgentResponseUpdate(contents=[_web_search_result("call_1")], role="tool", message_id="msg_result"),
        AgentResponseUpdate(contents=[Content.from_text(answer)], role="assistant", message_id="msg_answer"),
    ]


def _url_citation(
    *,
    url: str = _PYTHON_SOURCE_URL,
    title: str = "Python 3.13.15",
    start_index: int = 0,
    end_index: int = 6,
) -> Annotation:
    return Annotation(
        type="citation",
        url=url,
        title=title,
        annotated_regions=[{"type": "text_span", "start_index": start_index, "end_index": end_index}],
    )


def _expected_url_citation(
    *,
    url: str = _PYTHON_SOURCE_URL,
    title: str = "Python 3.13.15",
    start_index: int = 0,
    end_index: int = 6,
) -> dict[str, Any]:
    return {
        "type": "url_citation",
        "url": url,
        "title": title,
        "start_index": start_index,
        "end_index": end_index,
    }
