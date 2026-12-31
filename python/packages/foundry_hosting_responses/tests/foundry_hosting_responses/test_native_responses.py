# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, MutableMapping, Sequence
from contextlib import ExitStack, nullcontext, suppress
from functools import partial
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import httpx
import pytest
from agent_framework import (
    Agent,
    AgentExecutor,
    AgentResponse,
    AgentResponseUpdate,
    Annotation,
    BaseChatClient,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    ContinuationToken,
    Executor,
    Message,
    RawAgent,
    ResponseStream,
    UsageDetails,
    Workflow,
    WorkflowBuilder,
    WorkflowContext,
    WorkflowEvent,
    handler,
    response_handler,
)
from agent_framework._workflows._agent_utils import prepare_executor_run_kwargs
from agent_framework._workflows._const import RESOLVED_WORKFLOW_RUN_KWARGS_KEY, WORKFLOW_RUN_KWARGS_KEY
from agent_framework_foundry_hosting import (
    CheckpointStoreProvider,
    FoundryRequestScope,
    InvalidHostedRequest,
    WorkflowTurn,
)
from agent_framework_foundry_hosting._shared import (
    DEFAULT_ALLOWED_URI_SCHEMES,
    _validate_workflow_reply_uri_schemes,
)
from agent_framework_foundry_hosting._workflows_shared import (
    FoundryWorkflowBindingStore,
    HostedWorkflowRun,
    WorkflowConflictError,
    WorkflowHead,
)
from azure.ai.agentserver.core import FoundryAgentRequestContext, reset_request_context, set_request_context
from azure.ai.agentserver.responses import (
    FileResponseStore,
    InMemoryResponseProvider,
    ResponseContext,
    ResponseExitForRecovery,
)
from azure.ai.agentserver.responses._id_generator import IdGenerator
from azure.ai.agentserver.responses.aio import ResponseEventStream
from azure.ai.agentserver.responses.models import CreateResponse
from pydantic import BaseModel
from workflow_continuation_helpers import (  # pyright: ignore  # pyrefly: ignore  # ty: ignore[import-not-found]
    AnyReplyExecutor,
    UnlistedReply,
    build_agent_workflow,
    continuation_workflow,
)

from agent_framework_foundry_hosting_responses import (
    ResponsesHostServer,
    ResponsesRequest,
    ResponsesWorkflowHostServer,
)
from agent_framework_foundry_hosting_responses._responses_shared import (
    _OutputItemTracker,
    _SignalledIterator,
)
from agent_framework_foundry_hosting_responses._responses_workflow import (
    _record_buffered_usage,
    _validate_reply_part,
)

from .uri_policy_test_helpers import (  # pyrefly: ignore[missing-import] - pytest's importlib namespace
    CyclicReply,
    DataclassAttachmentReply,
    ModelAttachmentReply,
    SlotsAttachmentReply,
    SlotsSerializationReply,
    UriPolicyReplyExecutor,
    parse_workflow_with_uri_policy,
)
from .usage_test_helpers import (  # pyrefly: ignore[missing-import] - pytest's importlib namespace
    UsageOutputExecutor,
    UsageSequenceExecutor,
)
from .web_search_test_helpers import (  # pyrefly: ignore[missing-import] - pytest's importlib namespace
    _NATIVE_SEARCH_QUERY,
    _NATIVE_SEARCH_RESULT,
    _citation_reply,
    _CitationWorkflowExecutor,
    _collect_workflow_events,
    _expected_source_citations,
    _fail_after_workflow_stage,
    _gate_workflow_stage,
    _interrupt_after_workflow_event,
    _native_search_workflow,
    _ordered_citation_workflow,
    _PausedCitationExecutor,
    _read_citation_response,
    _record_workflow_stages,
    _recoverable_citation_workflow,
    _TextThenStructuredExecutor,
)


class _Ticket(BaseModel):
    text: str
    increment: int = 1


class _Summary(BaseModel):
    text: str
    count: int


class _PrivateToken(ContinuationToken):
    token: str


class _RecordingClient(BaseChatClient):
    STORES_BY_DEFAULT = True

    def __init__(self, calls: list[dict[str, Any]], lifecycle: list[str], *, violates_store: bool = False) -> None:
        super().__init__()
        self.calls = calls
        self.lifecycle = lifecycle
        self.violates_store = violates_store

    async def __aenter__(self) -> _RecordingClient:
        self.lifecycle.append("open")
        return self

    async def __aexit__(self, *args: object) -> None:
        self.lifecycle.append("close")

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        self.calls.append({"messages": list(messages), "options": dict(options), "kwargs": kwargs})

        async def updates() -> AsyncIterator[ChatResponseUpdate]:
            yield ChatResponseUpdate(
                role="assistant",
                contents=[Content.from_text("safe")],
                response_id="private-provider-id",
                conversation_id="private-service-id" if self.violates_store else None,
            )

        if stream:
            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

        async def response() -> ChatResponse:
            return ChatResponse(messages=[Message("assistant", "safe")])

        return response()


class _TypedCounter(Executor):
    def __init__(self) -> None:
        super().__init__("counter")

    @handler
    async def count(self, message: _Ticket, ctx: WorkflowContext[str, _Summary]) -> None:
        count = ctx.get_state("count", 0) + message.increment
        ctx.set_state("count", count)
        await ctx.yield_output(_Summary(text=message.text, count=count))


class _Review(Executor):
    def __init__(self, decisions: list[bool] | None = None) -> None:
        super().__init__("review")
        self.decisions = decisions

    @handler
    async def start(self, message: str, ctx: WorkflowContext[str, str]) -> None:
        await ctx.request_info(message, bool, request_id="first")
        await ctx.request_info(message, bool, request_id="second")

    @response_handler
    async def decide(self, request: str, response: bool, ctx: WorkflowContext[str, str]) -> None:
        if self.decisions is not None:
            self.decisions.append(response)
        await ctx.yield_output(f"{request}:{response}")


class _ContentReplies(Executor):
    def __init__(self, observed: list[tuple[str, Any]]) -> None:
        super().__init__("content_replies")
        self.observed = observed

    @handler
    async def start(self, message: str, ctx: WorkflowContext[str, Any]) -> None:
        await ctx.request_info("attachments", list[Content], request_id="attachments")
        await ctx.request_info("text", str, request_id="text")
        await ctx.request_info("single", Content, request_id="single")

    @response_handler
    async def resume_attachments(
        self, request: str, response: list[Content], ctx: WorkflowContext[Message, str]
    ) -> None:
        self.observed.append((request, response))
        await ctx.send_message(Message("user", contents=response))

    @response_handler
    async def resume_text(self, request: str, response: str, ctx: WorkflowContext[str, str]) -> None:
        self.observed.append((request, response))
        await ctx.yield_output(f"received {request}")

    @response_handler
    async def resume_single(self, request: str, response: Content, ctx: WorkflowContext[str, str]) -> None:
        self.observed.append((request, response))
        await ctx.yield_output(f"received {request}")


class _Approvals(Executor):
    def __init__(self) -> None:
        super().__init__("approvals")

    @handler
    async def start(self, message: str, ctx: WorkflowContext[str, str]) -> None:
        for request_id in ("first", "second"):
            call = Content.from_function_call(
                f"call-{request_id}",
                "delete",
                arguments={"path": message},
                id=request_id,
            )
            await ctx.request_info(
                Content.from_function_approval_request(request_id, call), Content, request_id=request_id
            )

    @response_handler
    async def decide(self, request: Content, response: Content, ctx: WorkflowContext[str, str]) -> None:
        await ctx.yield_output(f"{request.id}:{response.approved}")


class _McpApproval(Executor):
    def __init__(self) -> None:
        super().__init__("mcp_approval")

    @handler
    async def start(self, message: str, ctx: WorkflowContext[str, AgentResponse]) -> None:
        call = Content.from_function_call(
            "mcpr-provider-1",
            "search",
            arguments={"q": message},
            hosted=True,
            server_name="docs",
            additional_properties={"server_label": "docs"},
        )
        await ctx.request_info(
            Content.from_function_approval_request("mcpr-provider-1", call), Content, request_id="mcp-request"
        )

    @response_handler
    async def decide(self, request: Content, response: Content, ctx: WorkflowContext[str, AgentResponse | str]) -> None:
        if not response.approved:
            await ctx.yield_output("denied")
            return
        call = Content.from_mcp_server_tool_call(
            "mcp-call-1",
            "search",
            server_name="docs",
            arguments={"q": "x"},
            raw_representation={"approval_request_id": request.id},
        )
        await ctx.yield_output(AgentResponse(messages=[Message("assistant", [call])]))


class _Progress(Executor):
    def __init__(self, started: asyncio.Event, release: asyncio.Event, stopped: asyncio.Event) -> None:
        super().__init__("progress")
        self.started = started
        self.release = release
        self.stopped = stopped

    @handler
    async def step(self, message: int, ctx: WorkflowContext[int, AgentResponse]) -> None:
        if message == 1:
            self.started.set()
            try:
                await self.release.wait()
            finally:
                self.stopped.set()
        await ctx.yield_output(
            AgentResponse(
                messages=[Message("assistant", str(message))],
                usage_details={"input_token_count": 1, "output_token_count": 1, "total_token_count": 2},
            )
        )
        if message:
            await ctx.send_message(message - 1)


class _RegistryExecutor(Executor):
    def __init__(self, agent: Agent[Any]) -> None:
        super().__init__("registered_action")
        self._agents = {"registered": agent}

    @handler
    async def run_registered(self, message: str, ctx: WorkflowContext[str, Message]) -> None:
        run_kwargs = prepare_executor_run_kwargs(
            self.id,
            ctx.get_state(WORKFLOW_RUN_KWARGS_KEY, {}),
            ctx.get_state(RESOLVED_WORKFLOW_RUN_KWARGS_KEY),
        )
        options = run_kwargs.pop("options", None)
        result = await self._agents["registered"].run(message, options=options, **run_kwargs)
        await ctx.yield_output(result.messages[-1])


def _progress_factory(
    started: asyncio.Event,
    release: asyncio.Event,
    stopped: asyncio.Event,
) -> Callable[[ResponsesRequest], Workflow]:
    def create(request: ResponsesRequest) -> Workflow:
        progress = _Progress(started, release, stopped)
        return WorkflowBuilder(name="progress", start_executor=progress).add_edge(progress, progress).build()

    return create


async def _parse_count(request: ResponsesRequest) -> WorkflowTurn[int]:
    return WorkflowTurn(input=int(request.get_input_text() or ""))


async def _poll(client: httpx.AsyncClient, response_id: str) -> dict[str, Any]:
    for _ in range(150):
        response = await client.get(f"/responses/{response_id}")
        if response.status_code == 200 and response.json()["status"] not in ("queued", "in_progress"):
            return response.json()
        await asyncio.sleep(0.01)
    pytest.fail("The bounded local background response did not reach a terminal state.")


def _build(executor: Executor | None = None, *, name: str = "native-responses") -> Workflow:
    return WorkflowBuilder(name=name, start_executor=executor or _TypedCounter()).build()


async def _parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
    items = request.get_input_items()
    if any(item.get("type") in ("function_call_output", "mcp_approval_response") for item in items):
        return WorkflowTurn(responses=request.get_workflow_responses())
    return WorkflowTurn(input=_Ticket.model_validate_json(request.get_input_text() or ""))


async def _parse_text(request: ResponsesRequest) -> WorkflowTurn[Any]:
    items = request.get_input_items()
    if any(item.get("type") in ("function_call_output", "mcp_approval_response") for item in items):
        return WorkflowTurn(responses=request.get_workflow_responses())
    return WorkflowTurn(input=request.get_input_text())


def _server(
    source: Any = None,
    *,
    parser: Callable[..., Any] = _parse,
    response_store: Any = None,
    **kwargs: Any,
) -> ResponsesWorkflowHostServer:
    return ResponsesWorkflowHostServer(
        workflow=source or (lambda request: _build()),
        parse_input=parser,
        response_store=response_store or InMemoryResponseProvider(),
        checkpoint_store_provider=CheckpointStoreProvider(
            allowed_checkpoint_types=[
                f"{_Ticket.__module__}:{_Ticket.__qualname__}",
                f"{DataclassAttachmentReply.__module__}:{DataclassAttachmentReply.__qualname__}",
                f"{SlotsSerializationReply.__module__}:{SlotsSerializationReply.__qualname__}",
            ],
        ),
        agent_server_kwargs={"configure_observability": None},
        **kwargs,
    )


async def _post_raw(
    server: ResponsesWorkflowHostServer | ResponsesHostServer,
    input: Any,
    *,
    sandbox: str = "sandbox",
    user: str = "user",
    call: str = "call",
    **kwargs: Any,
) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        return await client.post(
            "/responses",
            params={"agent_session_id": sandbox},
            headers={"x-agent-user-id": user, "x-agent-foundry-call-id": call},
            json={"input": input, "agent_session_id": sandbox, **kwargs},
        )


async def _post(
    server: ResponsesWorkflowHostServer | ResponsesHostServer,
    input: Any,
    **kwargs: Any,
) -> dict[str, Any]:
    response = await _post_raw(server, input, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


def _assert_failed_in_stream(response: httpx.Response, message: str) -> None:
    assert response.status_code == 200, response.text
    if "text/event-stream" in response.headers.get("content-type", ""):
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        body = events[-1]["response"]
    else:
        body = response.json()
    assert body["status"] == "failed", body
    assert body["error"]["code"] == "invalid_prompt", body
    assert message in body["error"]["message"], body


def _texts(response: dict[str, Any]) -> list[str]:
    return [
        content["text"]
        for item in response["output"]
        if item["type"] == "message"
        for content in item["content"]
        if content["type"] == "output_text"
    ]


def _url_citation(*, start_index: int, end_index: int) -> Annotation:
    return Annotation(
        type="citation",
        url="http://test",
        title="Test URL",
        annotated_regions=[{"type": "text_span", "start_index": start_index, "end_index": end_index}],
    )


def _expected_url_citation(*, start_index: int, end_index: int) -> dict[str, Any]:
    return {
        "type": "url_citation",
        "url": "http://test",
        "title": "Test URL",
        "start_index": start_index,
        "end_index": end_index,
    }


async def test_typed_native_turns_use_fresh_graphs_and_exact_state() -> None:
    graphs: list[Workflow] = []
    scopes: list[FoundryRequestScope] = []

    def build(request: ResponsesRequest) -> Workflow:
        scopes.append(request.scope)
        graph = _build()
        graphs.append(graph)
        return graph

    provider = InMemoryResponseProvider()
    server = _server(build, response_store=provider)
    first = await _post(server, '{"text":"one","increment":2}')
    assert first["status"] == "completed", first
    assert first["output"][0]["type"] == "structured_outputs"
    assert first["output"][0]["output"] == {"text": "one", "count": 2}
    second = await _post(server, '{"text":"two","increment":3}', previous_response_id=first["id"], call="call-two")
    assert second["status"] == "completed", second
    assert second["output"][0]["output"] == {"text": "two", "count": 5}
    assert graphs[0] is not graphs[1]
    assert graphs[0].get_start_executor() is not graphs[1].get_start_executor()
    assert scopes[0].session_id == scopes[1].session_id == "sandbox"
    assert scopes[0].call_id != scopes[1].call_id
    restarted = _server(response_store=provider)
    third = await _post(restarted, '{"text":"three"}', previous_response_id=second["id"])
    assert third["status"] == "completed", third
    assert third["output"][0]["output"]["count"] == 6
    stale = await _post(server, '{"text":"fork"}', previous_response_id=first["id"])
    assert stale["status"] == "failed"
    store = FoundryWorkflowBindingStore(scopes[0])
    original, _ = await store.get_response(first["id"])
    latest, _ = await store.get_response(third["id"])
    assert original is not None and latest is not None
    assert original.binding.checkpoint_id != latest.binding.checkpoint_id
    assert "_internal_metadata" not in (first.get("metadata") or {})


async def test_default_checkpoint_provider_rejects_unallowlisted_typed_input_before_claim() -> None:
    server = ResponsesWorkflowHostServer(
        workflow=lambda request: _build(),
        parse_input=_parse,
        response_store=InMemoryResponseProvider(),
        agent_server_kwargs={"configure_observability": None},
    )

    response = await _post(server, '{"text":"typed"}')

    assert response["status"] == "failed"
    assert "checkpoint-allowlisted" in response["error"]["message"]
    record, _ = await FoundryWorkflowBindingStore(FoundryRequestScope("sandbox", "user", "call", False)).get_response(
        response["id"]
    )
    assert record is None


@pytest.mark.parametrize("different", [{"sandbox": "other"}, {"user": "other"}])
async def test_native_continuation_rejects_cross_scope(different: dict[str, str]) -> None:
    server = _server()
    first = await _post(server, '{"text":"one"}')
    second = await _post(server, '{"text":"two"}', previous_response_id=first["id"], **different)
    assert second["status"] == "failed"
    assert not second["output"]


@pytest.mark.parametrize("reclaim", [False, True])
async def test_reclaim_setting_selects_which_earlier_turns_keep_their_workflow_state(reclaim: bool) -> None:
    server = _server(reclaim_superseded_state=reclaim)
    response_ids: list[str] = []
    for number in range(1, 5):
        continuation = {"previous_response_id": response_ids[-1]} if response_ids else {}
        response = await _post(server, json.dumps({"text": f"turn {number}"}), **continuation)
        assert response["status"] == "completed", response
        assert response["output"][0]["output"]["count"] == number
        response_ids.append(response["id"])

    store = FoundryWorkflowBindingStore(FoundryRequestScope("sandbox", "user", "call", False))
    kept = [(await store.get_response(response_id))[0] is not None for response_id in response_ids]
    # Reclaim lags one turn: it keeps the current turn and the turn that it continued from.
    assert kept == ([False, False, True, True] if reclaim else [True, True, True, True])

    # A continuation from an earlier response is the caller's mistake with either setting.
    stale = await _post_raw(server, '{"text":"fork"}', previous_response_id=response_ids[0])
    _assert_failed_in_stream(stale, "no completed workflow checkpoint" if reclaim else "stale or forked")
    # The response store is separate, so the earlier response itself stays readable.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        stored = await client.get(
            f"/responses/{response_ids[0]}",
            params={"agent_session_id": "sandbox"},
            headers={"x-agent-user-id": "user", "x-agent-foundry-call-id": "call"},
        )
    assert stored.status_code == 200 and stored.json()["status"] == "completed"
    latest = await _post(server, '{"text":"next"}', previous_response_id=response_ids[-1])
    assert latest["status"] == "completed" and latest["output"][0]["output"]["count"] == 5


async def test_graph_change_cannot_choose_a_new_unrelated_checkpoint() -> None:
    provider = InMemoryResponseProvider()
    first = await _post(_server(response_store=provider), '{"text":"one"}')
    incompatible = _server(lambda request: _build(name="changed"), response_store=provider)
    second = await _post(incompatible, '{"text":"two"}', previous_response_id=first["id"])
    assert second["status"] == "failed"
    assert "graph" in second["error"]["message"]


class _UsageFanout(Executor):
    def __init__(self) -> None:
        super().__init__("fanout")

    @handler
    async def start(self, message: str, ctx: WorkflowContext[str]) -> None:
        await ctx.send_message(message, target_id="a")
        await ctx.send_message(message, target_id="a")
        await ctx.send_message(message, target_id="b")


class _UsageAgent(Executor):
    """Streams usage like the function-invocation loop: an increment, then a cumulative run snapshot."""

    def __init__(self, executor_id: str, usage: Sequence[tuple[int, Literal["append", "replace"]]]) -> None:
        super().__init__(executor_id)
        self.usage = usage

    @handler
    async def run(self, message: str, ctx: WorkflowContext[str, AgentResponseUpdate]) -> None:
        for input_tokens, merge_mode in self.usage:
            await ctx.yield_output(
                AgentResponseUpdate(
                    contents=[
                        Content.from_usage(
                            {"input_token_count": input_tokens, "output_token_count": input_tokens // 10},
                            merge_mode=merge_mode,
                        )
                    ],
                    role="assistant",
                )
            )
            await asyncio.sleep(0)
        if self.id == "b":
            await ctx.send_message(message, target_id="a")


async def test_workflow_usage_keeps_each_agent_run_when_snapshots_replace() -> None:
    def build(request: ResponsesRequest) -> Workflow:
        fanout = _UsageFanout()
        agent_a = _UsageAgent("a", [(100, "append"), (250, "replace")])
        agent_b = _UsageAgent("b", [(30, "replace"), (70, "replace")])
        return (
            WorkflowBuilder(name="usage", start_executor=fanout)
            .add_edge(fanout, agent_a)
            .add_edge(fanout, agent_b)
            .add_edge(agent_b, agent_a)
            .build()
        )

    response = await _post(_server(build, parser=_parse_text), "go")

    assert response["status"] == "completed", response
    # Agent a runs twice in the fan-out superstep and once more in the next superstep.
    assert (response["usage"]["input_tokens"], response["usage"]["output_tokens"]) == (3 * 250 + 70, 3 * 25 + 7)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("response_type", [AgentResponse, ChatResponse], ids=["agent-response", "chat-response"])
@pytest.mark.parametrize(
    ("total", "expected"),
    [
        pytest.param({"input_token_count": 40, "output_token_count": 4}, (40, 4), id="total-wins"),
        pytest.param({"input_token_count": 0, "output_token_count": 0}, (0, 0), id="zero-total-wins"),
        pytest.param({"input_token_count": 40}, (40, 0), id="partial-total-wins"),
        pytest.param({}, (40, 4), id="empty-total"),
        pytest.param({"input_token_count": None}, (40, 4), id="none-only-total"),
        pytest.param({"input_token_count": True}, (40, 4), id="boolean-only-total"),
        pytest.param({"provider_call_count": 1}, (40, 4), id="provider-only-total"),
        pytest.param(None, (40, 4), id="message-only"),
    ],
)
async def test_workflow_response_uses_total_or_message_usage_once(
    stream: bool,
    response_type: type[AgentResponse[Any] | ChatResponse[Any]],
    total: UsageDetails | None,
    expected: tuple[int, int],
) -> None:
    message = Message(
        "assistant",
        contents=[
            Content.from_text("answer"),
            Content.from_usage({"input_token_count": 40, "output_token_count": 4}),
        ],
    )
    original_message = message.to_dict()
    output = response_type(messages=[message], usage_details=total)
    server = _server(lambda request: _build(UsageOutputExecutor(output)), parser=_parse_text)

    response = await _post_raw(server, "go", stream=stream)

    assert response.status_code == 200, response.text
    if stream:
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        body = events[-1]["response"]
    else:
        body = response.json()
    assert body["status"] == "completed", body
    assert _texts(body) == ["answer"]
    assert (body["usage"]["input_tokens"], body["usage"]["output_tokens"]) == expected
    assert message.to_dict() == original_message


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fail", [False, True], ids=["completed", "failed"])
@pytest.mark.parametrize("response_type", [AgentResponse, ChatResponse], ids=["agent-response", "chat-response"])
@pytest.mark.parametrize(("merge_mode", "expected"), [("append", (30, 3)), ("replace", (20, 2))])
async def test_workflow_response_total_preserves_message_usage_merge_mode(
    stream: bool,
    fail: bool,
    response_type: type[AgentResponse[Any] | ChatResponse[Any]],
    merge_mode: Literal["append", "replace"],
    expected: tuple[int, int],
) -> None:
    usage: UsageDetails = {"input_token_count": 20, "output_token_count": 2}
    message = Message(
        "assistant",
        contents=[Content.from_usage(usage, merge_mode=merge_mode)],
    )
    initial = AgentResponseUpdate(
        contents=[Content.from_usage({"input_token_count": 10, "output_token_count": 1}, merge_mode="replace")]
    )
    output = response_type(messages=[message], usage_details=usage)
    server = _server(lambda request: _build(UsageSequenceExecutor([initial, output], fail=fail)), parser=_parse_text)

    response = await _post_raw(server, "go", stream=stream)

    if stream:
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        body = events[-1]["response"]
    else:
        body = response.json()
    assert body["status"] == ("failed" if fail else "completed"), body
    assert (body["usage"]["input_tokens"], body["usage"]["output_tokens"]) == expected


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fail", [False, True], ids=["completed", "failed"])
@pytest.mark.parametrize(
    ("message_usages", "expected"),
    [
        ([({"input_token_count": 15}, "replace"), ({"input_token_count": 5}, "append")], 20),
        ([({"input_token_count": 15}, "append"), ({"input_token_count": 5}, "replace")], 20),
        ([({"input_token_count": 15}, "append"), ({"input_token_count": 5}, "append")], 30),
        ([({}, "replace"), ({"input_token_count": 20}, "append")], 30),
    ],
    ids=["replace-then-append", "append-then-replace", "append-only", "empty-replace"],
)
async def test_workflow_response_total_preserves_multi_message_usage_mode(
    stream: bool,
    fail: bool,
    message_usages: list[tuple[UsageDetails, Literal["append", "replace"]]],
    expected: int,
) -> None:
    initial = AgentResponseUpdate(contents=[Content.from_usage({"input_token_count": 10}, merge_mode="replace")])
    messages = [
        Message("assistant", contents=[Content.from_usage(usage, merge_mode=mode)]) for usage, mode in message_usages
    ]
    output = AgentResponse(messages=messages, usage_details={"input_token_count": 20})
    server = _server(lambda request: _build(UsageSequenceExecutor([initial, output], fail=fail)), parser=_parse_text)

    response = await _post_raw(server, "go", stream=stream)

    if stream:
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        body = events[-1]["response"]
    else:
        body = response.json()
    assert body["status"] == ("failed" if fail else "completed"), body
    assert body["usage"]["input_tokens"] == expected


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fail", [False, True], ids=["completed", "failed"])
@pytest.mark.parametrize(
    "empty_usage", [{}, {"input_token_count": None}, {"input_token_count": True}, {"provider_call_count": 1}]
)
async def test_workflow_empty_message_usage_does_not_replace_previous_usage(
    stream: bool, fail: bool, empty_usage: UsageDetails
) -> None:
    initial = AgentResponseUpdate(contents=[Content.from_usage({"input_token_count": 10}, merge_mode="replace")])
    message = Message("assistant", contents=[Content.from_usage(empty_usage, merge_mode="replace")])
    server = _server(lambda request: _build(UsageSequenceExecutor([initial, message], fail=fail)), parser=_parse_text)

    response = await _post_raw(server, "go", stream=stream)

    if stream:
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        body = events[-1]["response"]
    else:
        body = response.json()
    assert body["status"] == ("failed" if fail else "completed"), body
    assert body["usage"]["input_tokens"] == 10


class _UsageThenFail(Executor):
    def __init__(self, output: Any) -> None:
        super().__init__("usage_then_fail")
        self.output = output

    @handler
    async def run(self, message: str, ctx: WorkflowContext[str, Any]) -> None:
        await ctx.yield_output(self.output)
        raise RuntimeError("boom")


@pytest.mark.parametrize(
    "shape", ["message", "messages", "agent_response", "agent_response_usage", "chat_response_usage"]
)
async def test_workflow_failure_reports_usage_consumed_before_the_failure(shape: str) -> None:
    usage: UsageDetails = {"input_token_count": 40, "output_token_count": 4}
    usage_content = Content.from_usage(usage)
    if shape == "message":
        output: Any = Message(role="assistant", contents=[usage_content])
    elif shape == "messages":
        output = [Message(role="assistant", contents=[usage_content])]
    elif shape == "agent_response":
        output = AgentResponse(messages=[Message(role="assistant", contents=[usage_content])], usage_details=usage)
    elif shape == "agent_response_usage":
        output = AgentResponse(messages=[], usage_details=usage)
    else:
        output = ChatResponse(messages=[], usage_details=usage)

    response = await _post(
        _server(
            lambda request: WorkflowBuilder(name="fail", start_executor=_UsageThenFail(output)).build(),
            parser=_parse_text,
        ),
        "go",
    )

    assert response["status"] == "failed", response
    assert (response["usage"]["input_tokens"], response["usage"]["output_tokens"]) == (40, 4)


def test_workflow_failure_does_not_count_executor_input_usage() -> None:
    tracker = _OutputItemTracker(ResponseEventStream(response_id="response"))
    response = AgentResponse(messages=[], usage_details={"input_token_count": 40})
    _record_buffered_usage(tracker, [WorkflowEvent("executor_invoked", data=response, executor_id="executor")])
    assert tracker.usage is None


@pytest.mark.parametrize("abort_fails", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("failure", "code"),
    [("rejected-input", "invalid_prompt"), ("lost-claim", "conversation_locked")],
)
async def test_caller_visible_failure_code_requires_persisted_abort(
    abort_fails: bool, stream: bool, failure: str, code: str
) -> None:
    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        if failure == "rejected-input":
            raise InvalidHostedRequest("prompt must be a string")
        return await _parse(request)

    server = _server(parser=parse)
    with ExitStack() as patches:
        if failure == "lost-claim":
            lost = WorkflowConflictError("Another request advanced this workflow; reload before retrying.")
            patches.enter_context(patch.object(HostedWorkflowRun, "claim", new=AsyncMock(side_effect=lost)))
        if abort_fails:
            patches.enter_context(
                patch.object(HostedWorkflowRun, "abort", new=AsyncMock(side_effect=RuntimeError("storage unavailable")))
            )
        response = await _post_raw(server, '{"text":"one"}', stream=stream)

    assert response.status_code == 200
    body = (
        [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")][-1]["response"]
        if stream
        else response.json()
    )
    assert body["status"] == "failed", body
    # A specific code tells the caller that a retry or a corrected request is safe; an unknown stored state is not.
    assert body["error"]["code"] == ("server_error" if abort_fails else code), body
    assert "storage unavailable" not in response.text


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("continuation", "message"),
    [
        ({}, "This workflow is awaiting replies; do not replace them with new input."),
        ({"store": False}, "store=false workflow requests cannot continue stored state; start a one-shot turn."),
        ({"sandbox": "other"}, "The previous response has no completed workflow checkpoint in this trusted scope."),
        ({"user": "other"}, "The previous response has no completed workflow checkpoint in this trusted scope."),
    ],
    ids=["new-input-while-replies-are-pending", "store-false", "other-sandbox", "other-user"],
)
async def test_caller_mistake_in_a_continuation_is_invalid_prompt_with_its_reason(
    continuation: dict[str, Any], message: str, stream: bool
) -> None:
    server = _server(lambda request: _build(_Approvals()), parser=_parse_text)
    first = await _post(server, "/safe")
    assert first["status"] == "completed", first

    rejected = await _post_raw(server, "new input", previous_response_id=first["id"], stream=stream, **continuation)

    _assert_failed_in_stream(rejected, message)
    # State of another user or sandbox reads exactly like state that does not exist.
    unknown = await _post_raw(server, "new input", previous_response_id="caresp_" + "0" * 50, stream=stream)
    _assert_failed_in_stream(
        unknown, "The previous response has no completed workflow checkpoint in this trusted scope."
    )


class _ReplaceUsageClient(BaseChatClient):
    """Streams each call's usage as one native ``replace`` snapshot, as Bedrock, Gemini or Ollama do."""

    def __init__(self) -> None:
        super().__init__()
        self.call_count = 0

    def _inner_get_response(
        self, *, messages: Sequence[Message], stream: bool, options: Mapping[str, Any], **kwargs: Any
    ) -> ResponseStream[ChatResponseUpdate, ChatResponse]:
        self.call_count += 1
        usage: UsageDetails = {"input_token_count": 10 * self.call_count, "output_token_count": self.call_count}

        async def updates() -> AsyncIterator[ChatResponseUpdate]:
            yield ChatResponseUpdate(role="assistant", contents=[Content.from_text(f"run {self.call_count}")])
            yield ChatResponseUpdate(contents=[Content.from_usage(usage, merge_mode="replace")], finish_reason="stop")

        return ResponseStream(updates(), finalizer=ChatResponse.from_updates)


class _AutonomousAgentExecutor(AgentExecutor):
    """Runs its agent twice in one invocation, like handoff autonomous mode."""

    async def _run_agent_streaming(
        self, ctx: WorkflowContext[Any, AgentResponseUpdate], *, messages: list[Message] | None = None
    ) -> AgentResponse | None:
        await super()._run_agent_streaming(ctx, messages=messages)
        return await super()._run_agent_streaming(ctx, messages=messages)


async def test_workflow_usage_keeps_each_agent_run_within_one_executor_invocation() -> None:
    def build(request: ResponsesRequest) -> Workflow:
        agent = Agent(client=_ReplaceUsageClient(), name="usage")
        return WorkflowBuilder(name="usage", start_executor=_AutonomousAgentExecutor(agent, id="agent")).build()

    response = await _post(_server(build, parser=_parse_text), "go")

    assert response["status"] == "completed", response
    assert (response["usage"]["input_tokens"], response["usage"]["output_tokens"]) == (10 + 20, 1 + 2)


async def test_factory_agents_are_entered_only_for_a_validated_turn() -> None:
    events: list[str] = []

    async def reject(request: ResponsesRequest) -> WorkflowTurn[Any]:
        raise InvalidHostedRequest("This input is not accepted.")

    rejecting = _server(lambda request: build_agent_workflow(events), parser=reject)
    rejected = await _post(rejecting, "hello")
    assert rejected["status"] == "failed", rejected
    assert events == []

    accepting = _server(lambda request: build_agent_workflow(events), parser=_parse_text)
    completed = await _post(accepting, "hello")
    assert completed["status"] == "completed", completed
    assert events == ["enter", "run", "exit"]


async def test_failed_agent_entry_does_not_claim_the_conversation() -> None:
    events: list[str] = []
    failures = [True, False]
    server = _server(lambda request: build_agent_workflow(events, fail_enter=failures.pop(0)), parser=_parse_text)

    failed = await _post(server, "one", conversation="conv_entry")
    assert failed["status"] == "failed", failed
    retried = await _post(server, "two", conversation="conv_entry")
    assert retried["status"] == "completed", retried


async def test_unallowlisted_reply_is_rejected_before_claim_and_valid_retry_succeeds() -> None:
    replies: list[object] = []

    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        if not any(item.get("type") == "function_call_output" for item in request.get_input_items()):
            return WorkflowTurn(input=request.get_input_text())
        return WorkflowTurn(
            responses={
                request_id: UnlistedReply(value["value"]) if value.get("kind") == "custom" else value
                for request_id, value in request.get_workflow_responses().items()
            }
        )

    server = _server(lambda request: _build(AnyReplyExecutor(replies), name="any-reply"), parser=parse)
    first = await _post(server, "review")
    assert first["status"] == "completed", first
    call_ids = [item["call_id"] for item in first["output"]]
    assert len(call_ids) == 2

    def reply(second: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"type": "function_call_output", "call_id": call_ids[0], "output": json.dumps({"accepted": True})},
            {"type": "function_call_output", "call_id": call_ids[1], "output": json.dumps(second)},
        ]

    rejected = await _post(
        server, reply({"kind": "custom", "value": "private-token"}), previous_response_id=first["id"]
    )
    assert rejected["status"] == "failed", rejected
    assert rejected["error"]["code"] == "invalid_prompt", rejected
    assert "reply uses an application type that is not checkpoint-allowlisted" in rejected["error"]["message"]
    assert "private-token" not in json.dumps(rejected)
    assert replies == []

    completed = await _post(server, reply({"accepted": False}), previous_response_id=first["id"])
    assert completed["status"] == "completed", completed
    assert replies == [{"accepted": True}, {"accepted": False}]


@pytest.mark.parametrize("stream", [False, True])
async def test_generic_pending_replies_are_complete_and_consumed_once(stream: bool) -> None:
    decisions: list[bool] = []
    server = _server(lambda request: _build(_Review(decisions)), parser=_parse_text)
    first = await _post(server, "review")
    assert first["status"] == "completed", first
    call_ids = [item["call_id"] for item in first["output"]]
    assert len(set(call_ids)) == 2
    partial = await _post(
        server,
        [{"type": "function_call_output", "call_id": call_ids[0], "output": "true"}],
        previous_response_id=first["id"],
    )
    assert partial["status"] == "failed"
    assert not partial["output"]
    full = [
        {"type": "function_call_output", "call_id": call_ids[0], "output": "true"},
        {"type": "function_call_output", "call_id": call_ids[1], "output": "false"},
    ]
    duplicate = await _post(server, [full[0], dict(full[0]), full[1]], previous_response_id=first["id"])
    assert duplicate["status"] == "failed"
    assert not duplicate["output"]
    completed = await _post(server, full, previous_response_id=first["id"])
    assert completed["status"] == "completed", completed
    assert _texts(completed) == ["review:True", "review:False"]
    replay = await _post_raw(server, full, previous_response_id=first["id"], stream=stream)
    _assert_failed_in_stream(replay, "stale or forked")
    body = (
        [json.loads(line[6:]) for line in replay.text.splitlines() if line.startswith("data: ")][-1]["response"]
        if stream
        else replay.json()
    )
    assert not body["output"]
    assert decisions == [True, False]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        retrieved = await client.get(
            f"/responses/{completed['id']}",
            params={"agent_session_id": "sandbox"},
            headers={"x-agent-user-id": "user", "x-agent-foundry-call-id": "call"},
        )
    assert retrieved.status_code == 200
    assert retrieved.json() == completed


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("bare_raw", [False, True])
async def test_hitl_foreground_provider_progress_completes_and_persists(
    stream: bool, restart: bool, bare_raw: bool
) -> None:
    calls: list[dict[str, Any]] = []
    responses = InMemoryResponseProvider()

    def create(request: ResponsesRequest) -> Workflow:
        return continuation_workflow(calls, bare_raw=bare_raw)

    server = _server(create, parser=_parse_text, response_store=responses)
    first = await _post(server, "review", store=True)
    assert first["status"] == "completed", first
    call_ids = [item["call_id"] for item in first["output"]]
    assert len(set(call_ids)) == 2
    assert not calls
    if restart:
        server = _server(create, parser=_parse_text, response_store=responses)
    replies = [
        {"type": "function_call_output", "call_id": call_id, "output": json.dumps(reply)}
        for call_id, reply in zip(call_ids, ("approved", "confirmed"))
    ]
    response = await _post_raw(server, replies, previous_response_id=first["id"], store=True, stream=stream)
    assert response.status_code == 200
    if stream:
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        completed = next(event["response"] for event in events if event["type"] == "response.completed")
    else:
        completed = response.json()
    assert completed["status"] == "completed", completed
    assert _texts(completed) == ["APPROVED"]
    assert len(calls) == 1
    assert "continuation_token" not in response.text
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        retrieved = await client.get(
            f"/responses/{completed['id']}",
            params={"agent_session_id": "sandbox"},
            headers={"x-agent-user-id": "user"},
        )
    assert retrieved.status_code == 200
    assert retrieved.json()["status"] == "completed"
    assert _texts(retrieved.json()) == ["APPROVED"]
    replay = await _post(server, replies, previous_response_id=first["id"], store=True)
    assert replay["status"] == "failed"
    assert len(calls) == 1


@pytest.mark.parametrize(
    "part",
    [
        {"type": "input_text", "text": 123},
        {"type": "output_text"},
        {"type": "refusal", "refusal": None},
        {"type": "reasoning_text", "text": ["x"]},
        {"type": "input_image", "image_url": 42},
        {"type": "input_image", "file_id": "file-image", "detail": 1},
        {"type": "input_file", "file_id": ["file-pdf"]},
        {"type": "input_file", "file_url": "https://example.com/guide.pdf", "filename": 7},
        {"type": "input_file", "file_id": ""},
        {"type": "computer_screenshot", "image_url": 5},
        {"type": "audio"},
        {"text": "missing type"},
        "not a part",
    ],
)
def test_validate_reply_part_rejects_malformed_fields(part: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        _validate_reply_part(part)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("response_type", "output"),
    [
        (Content, {"type": "uri", "uri": "gs://bucket/file.pdf"}),
        (Content, {"type": "hosted_file", "file_id": "provider:file-1", "uri": "urn:example:attachment"}),
        (list[Content], '[{"type":"uri","uri":"gs://bucket/file.pdf"}]'),
        (Message, '{"role":"user","contents":[{"type":"input_image","uri":"urn:example:attachment"}]}'),
        (Message, '{"role":"user","contents":[{"type":"uri","uri":"gs://bucket/file.pdf"}]}'),
        (
            Message,
            (
                '{"role":"user","contents":[{"type":"function_result","call_id":"nested",'
                '"items":[{"type":"uri","uri":"gs://bucket/file.pdf"}]}]}'
            ),
        ),
        (
            Content,
            {"type": "function_result", "call_id": "nested", "items": [{"type": "uri", "uri": "gs://bucket/file.pdf"}]},
        ),
        (
            Content,
            {"type": "computer_tool_result", "screenshot": {"type": "uri", "uri": "gs://bucket/screenshot.png"}},
        ),
        (dict[str, Content], {"attachment": {"type": "uri", "uri": "gs://bucket/file.pdf"}}),
        (dict[str, Content], '{"attachment":{"type":"uri","uri":"gs://bucket/file.pdf"}}'),
        (DataclassAttachmentReply, {"attachment": {"type": "uri", "uri": "gs://bucket/file.pdf"}}),
        (DataclassAttachmentReply, '{"attachment":{"type":"uri","uri":"gs://bucket/file.pdf"}}'),
        (SlotsSerializationReply, {"attachment": {"type": "uri", "uri": "gs://bucket/file.pdf"}}),
        (SlotsSerializationReply, '{"attachment":{"type":"uri","uri":"gs://bucket/file.pdf"}}'),
    ],
    ids=[
        "content",
        "hosted-file-with-uri",
        "json-list",
        "message-with-image-uri",
        "message",
        "message-nested-items",
        "nested-items",
        "screenshot",
        "dict",
        "json-dict",
        "dataclass",
        "json-dataclass",
        "slots-from-dict",
        "json-slots-from-dict",
    ],
)
async def test_workflow_reply_uri_policy_rejects_coerced_attachments_before_claim(
    stream: bool, response_type: Any, output: Any
) -> None:
    observed: list[Any] = []
    server = _server(
        lambda request: _build(UriPolicyReplyExecutor(response_type, observed)),
        parser=_parse_text,
    )
    first = await _post(server, "attach")
    assert first["status"] == "completed", first
    call_id = first["output"][0]["call_id"]
    store = FoundryWorkflowBindingStore(FoundryRequestScope("sandbox", "user", "call", False))
    before, before_version = await store.get_response(first["id"])
    assert before is not None
    items = [{"type": "function_call_output", "call_id": call_id, "output": output}]
    # Exercise decoded Content mappings too, beyond the SDK wire schema's string/list outputs.
    with (
        patch.object(HostedWorkflowRun, "claim", new_callable=AsyncMock) as claim,
        patch.object(ResponsesRequest, "get_input_items", return_value=items)
        if isinstance(output, dict)
        else nullcontext(),
    ):
        rejected = await _post_raw(
            server,
            [
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": json.dumps(output) if isinstance(output, dict) else output,
                }
            ],
            previous_response_id=first["id"],
            stream=stream,
        )
        _assert_failed_in_stream(rejected, "attachment URI")
        claim.assert_not_awaited()
    assert observed == []
    after, after_version = await store.get_response(first["id"])
    assert after == before
    assert after_version == before_version
    if stream:
        events = [json.loads(line[6:]) for line in rejected.text.splitlines() if line.startswith("data: ")]
        rejected_id = events[-1]["response"]["id"]
    else:
        rejected_id = rejected.json()["id"]
    rejected_binding, _ = await store.get_response(rejected_id)
    assert rejected_binding is None

    safe_reply: Any = [{"type": "input_file", "file_url": "https://example.com/file.pdf"}]
    if isinstance(output, dict) and output.get("type") == "hosted_file":
        safe_reply = json.dumps({"type": "hosted_file", "file_id": "provider:file-1"})
    elif response_type == list[Content]:
        safe_reply = json.dumps([{"type": "uri", "uri": "https://example.com/file.pdf"}])
    elif response_type is Message:
        safe_reply = json.dumps({
            "role": "user",
            "contents": [{"type": "uri", "uri": "https://example.com/file.pdf"}],
        })
    elif response_type in (dict[str, Content], DataclassAttachmentReply, SlotsSerializationReply):
        safe_reply = json.dumps({"attachment": {"type": "uri", "uri": "https://example.com/file.pdf"}})
    completed = await _post(
        server,
        [{"type": "function_call_output", "call_id": call_id, "output": safe_reply}],
        previous_response_id=first["id"],
    )
    assert completed["status"] == "completed", completed
    assert len(observed) == 1


@pytest.mark.parametrize(
    "build",
    [
        lambda content: SlotsAttachmentReply(attachments=(content,)),
        lambda content: ModelAttachmentReply(attachment=content),
        lambda content: ModelAttachmentReply.model_validate({"extra": [content]}),
        lambda content: {"nested": frozenset({CyclicReply(content)})},
    ],
    ids=["slots-dataclass", "model-field", "model-extra", "set-and-cycle"],
)
def test_workflow_reply_uri_policy_traverses_coerced_shapes(build: Callable[[Content], Any]) -> None:
    rejected = build(Content.from_uri("gs://bucket/file.pdf", media_type="application/pdf"))
    allowed = build(Content.from_uri("https://example.com/file.pdf", media_type="application/pdf"))

    with pytest.raises(InvalidHostedRequest, match="attachment URI"):
        _validate_workflow_reply_uri_schemes([rejected], DEFAULT_ALLOWED_URI_SCHEMES)
    _validate_workflow_reply_uri_schemes([allowed], DEFAULT_ALLOWED_URI_SCHEMES)
    _validate_workflow_reply_uri_schemes([{"type": "uri", "uri": "gs://bucket/plain.pdf"}], DEFAULT_ALLOWED_URI_SCHEMES)


async def test_workflow_reply_uri_policy_preserves_application_dicts() -> None:
    observed: list[Any] = []
    server = _server(lambda request: _build(UriPolicyReplyExecutor(dict, observed)), parser=_parse_text)
    first = await _post(server, "data")
    assert first["status"] == "completed", first
    output = {"type": "input_image", "image_url": "gs://bucket/not-an-attachment.png"}
    items = [{"type": "function_call_output", "call_id": first["output"][0]["call_id"], "output": output}]
    with patch.object(ResponsesRequest, "get_input_items", return_value=items):
        completed = await _post(
            server,
            [{**items[0], "output": json.dumps(output)}],
            previous_response_id=first["id"],
        )
    assert completed["status"] == "completed", completed
    assert observed == [output]


@pytest.mark.parametrize(
    ("allowed_uri_schemes", "output", "accepted"),
    [
        ({"gs"}, {"type": "uri", "uri": "gs://bucket/file.pdf"}, True),
        (None, {"type": "uri", "uri": "gs://bucket/file.pdf"}, True),
        (set(), [{"type": "input_file", "file_data": "data:application/pdf;base64,JVBERg=="}], False),
        ({"https"}, [{"type": "input_file", "file_data": "data:text/plain;base64,aGVsbG8="}], False),
        ({"data"}, [{"type": "input_file", "file_data": "data:application/pdf;base64,JVBERg=="}], True),
        ({"data"}, [{"type": "input_file", "file_data": "data:text/plain;base64,aGVsbG8="}], True),
    ],
)
async def test_workflow_reply_uri_policy_honors_overrides(
    allowed_uri_schemes: set[str] | None, output: Any, accepted: bool
) -> None:
    observed: list[Any] = []
    server = _server(
        lambda request: _build(UriPolicyReplyExecutor(Content, observed)),
        parser=partial(parse_workflow_with_uri_policy, allowed_uri_schemes=allowed_uri_schemes),
    )
    first = await _post(server, "attach")
    response = await _post(
        server,
        [
            {
                "type": "function_call_output",
                "call_id": first["output"][0]["call_id"],
                "output": output if isinstance(output, list) else [{"type": "input_file", "file_url": output["uri"]}],
            }
        ],
        previous_response_id=first["id"],
    )
    assert response["status"] == ("completed" if accepted else "failed"), response
    assert len(observed) == int(accepted)
    if not accepted:
        assert "attachment URI" in response["error"]["message"]


@pytest.mark.parametrize("stream", [False, True])
async def test_content_request_info_replies_convert_responses_parts(stream: bool) -> None:
    observed: list[tuple[str, Any]] = []
    calls: list[dict[str, Any]] = []
    lifecycle: list[str] = []

    def build(request: ResponsesRequest) -> Workflow:
        content_replies = _ContentReplies(observed)
        recipient = AgentExecutor(
            Agent(client=_RecordingClient(calls, lifecycle), name="recipient"),
            id="recipient",
        )
        return (
            WorkflowBuilder(name="content-replies", start_executor=content_replies)
            .add_edge(content_replies, recipient)
            .build()
        )

    server = _server(build, parser=_parse_text)
    first = await _post(server, "review")
    assert first["status"] == "completed", first
    call_ids = {json.loads(item["arguments"])["request"]: item["call_id"] for item in first["output"]}
    assert set(call_ids) == {"attachments", "text", "single"}

    attachment_reply = {
        "type": "function_call_output",
        "call_id": call_ids["attachments"],
        "output": [
            {"type": "input_text", "text": "Read the attached files."},
            {
                "type": "input_file",
                "file_data": "data:application/pdf;base64,JVBERi0xLjQK",
                "filename": "guide.pdf",
            },
            {"type": "input_image", "image_url": "data:image/png;base64,aGVsbG8="},
            {"type": "input_file", "file_id": "file-pdf", "filename": "hosted.pdf"},
            {"type": "input_image", "file_id": "file-image"},
        ],
    }
    text_reply = {"type": "function_call_output", "call_id": call_ids["text"], "output": "plain text"}
    single_reply = {
        "type": "function_call_output",
        "call_id": call_ids["single"],
        "output": [{"type": "input_file", "file_url": "https://example.com/guide.pdf", "filename": "guide.pdf"}],
    }
    replies = [attachment_reply, text_reply, single_reply]

    invalid_single = {
        **single_reply,
        "output": [
            {"type": "input_text", "text": "first"},
            {"type": "input_text", "text": "second"},
        ],
    }
    invalid = await _post(
        server,
        [attachment_reply, text_reply, invalid_single],
        previous_response_id=first["id"],
    )
    assert invalid["status"] == "failed"
    assert not invalid["output"]
    assert not observed

    invalid_attachment = {
        **attachment_reply,
        "output": [{"type": "input_image", "image_url": "data:image/png;base64"}],
    }
    invalid = await _post(
        server,
        [invalid_attachment, text_reply, single_reply],
        previous_response_id=first["id"],
    )
    assert invalid["status"] == "failed"
    assert "typed content workflow reply" in invalid["error"]["message"]
    assert not observed

    for malformed_part in (
        {"type": "input_text", "text": 123},
        {"type": "refusal", "refusal": None},
        {"type": "input_image", "image_url": 42},
        {"type": "input_file", "file_id": ["file-pdf"]},
        {"type": "input_file", "file_url": "https://example.com/guide.pdf", "filename": 7},
        {"type": "input_file"},
        {"type": "input_image", "image_url": ""},
    ):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
            response = await client.post(
                "/responses",
                params={"agent_session_id": "sandbox"},
                headers={"x-agent-user-id": "user", "x-agent-foundry-call-id": "call"},
                json={
                    "input": [{**attachment_reply, "output": [malformed_part]}, text_reply, single_reply],
                    "agent_session_id": "sandbox",
                    "previous_response_id": first["id"],
                },
            )
        if response.status_code != 400:
            assert response.status_code == 200, response.text
            assert response.json()["status"] == "failed", malformed_part
            assert "typed content workflow reply" in response.json()["error"]["message"]
        assert not observed

    partial = await _post(
        server,
        [attachment_reply],
        previous_response_id=first["id"],
    )
    assert partial["status"] == "failed"
    assert not partial["output"]

    mixed = await _post(
        server,
        [
            *replies,
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "new input"}]},
        ],
        previous_response_id=first["id"],
    )
    assert mixed["status"] == "failed"
    assert not mixed["output"]

    if stream:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
            response = await client.post(
                "/responses",
                params={"agent_session_id": "sandbox"},
                headers={"x-agent-user-id": "user", "x-agent-foundry-call-id": "call"},
                json={
                    "input": replies,
                    "agent_session_id": "sandbox",
                    "previous_response_id": first["id"],
                    "stream": True,
                },
            )
        assert response.status_code == 200, response.text
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        completed = next(event["response"] for event in events if event["type"] == "response.completed")
    else:
        completed = await _post(server, replies, previous_response_id=first["id"])

    assert completed["status"] == "completed", completed
    assert {"received text", "received single", "safe"} <= set(_texts(completed))
    content_replies = dict(observed)
    attachments = content_replies["attachments"]
    assert isinstance(attachments, list)
    assert [content.type for content in attachments] == ["text", "data", "data", "hosted_file", "hosted_file"]
    assert attachments[0].text == "Read the attached files."
    assert attachments[1].uri == "data:application/pdf;base64,JVBERi0xLjQK"
    assert attachments[1].name == "guide.pdf"
    assert attachments[2].uri == "data:image/png;base64,aGVsbG8="
    assert attachments[3].file_id == "file-pdf"
    assert attachments[3].name == "hosted.pdf"
    assert attachments[4].file_id == "file-image"
    assert content_replies["text"] == "plain text"
    single = content_replies["single"]
    assert isinstance(single, Content)
    assert single.type == "uri"
    assert single.uri == "https://example.com/guide.pdf"
    assert single.name == "guide.pdf"
    assert len(calls) == 1
    agent_message = next(message for message in calls[0]["messages"] if message.role == "user")
    assert [content.uri for content in agent_message.contents if content.type in ("uri", "data")] == [
        "data:application/pdf;base64,JVBERi0xLjQK",
        "data:image/png;base64,aGVsbG8=",
    ]
    assert [content.file_id for content in agent_message.contents if content.type == "hosted_file"] == [
        "file-pdf",
        "file-image",
    ]


async def test_named_conversation_rejects_old_wire_replies_when_core_request_ids_repeat() -> None:
    server = _server(lambda request: _build(_Review()), parser=_parse_text)
    conversation = IdGenerator.new_id("conv")
    first = await _post(server, "old question", conversation=conversation)
    old_ids = [item["call_id"] for item in first["output"]]
    old_replies = [{"type": "function_call_output", "call_id": wire_id, "output": "true"} for wire_id in old_ids]
    completed = await _post(server, old_replies, conversation=conversation)
    assert completed["status"] == "completed", completed
    next_pause = await _post(server, "new question", conversation=conversation)
    assert next_pause["status"] == "completed", next_pause
    new_ids = [item["call_id"] for item in next_pause["output"]]
    assert set(new_ids).isdisjoint(old_ids)
    replay = await _post(server, old_replies, conversation=conversation)
    assert replay["status"] == "failed" and not replay["output"]
    new_replies = [{"type": "function_call_output", "call_id": wire_id, "output": "false"} for wire_id in new_ids]
    accepted = await _post(server, new_replies, conversation=conversation)
    assert accepted["status"] == "completed", accepted
    assert _texts(accepted) == ["new question:False", "new question:False"]


async def test_approval_wire_ids_bind_only_to_exact_pending_checkpoint() -> None:
    server = _server(lambda request: _build(_Approvals()), parser=_parse_text)
    first = await _post(server, "/safe")
    assert first["status"] == "completed", first
    wire_ids = [item["id"] for item in first["output"] if item["type"] == "mcp_approval_request"]
    assert len(wire_ids) == 2
    full = [
        {"type": "mcp_approval_response", "approval_request_id": wire_ids[0], "approve": True},
        {"type": "mcp_approval_response", "approval_request_id": wire_ids[1], "approve": False},
    ]
    for replies, message in (
        (full[:1], "complete pending workflow request batch"),
        ([full[0], dict(full[0]), full[1]], "Duplicate workflow replies"),
        ([{**full[0], "approval_request_id": "forged"}, full[1]], "unavailable in this exact pending checkpoint"),
        ([*full, {"type": "message", "role": "user", "content": "more"}], "cannot be mixed with new input"),
    ):
        for stream in (False, True):
            rejected = await _post_raw(server, replies, previous_response_id=first["id"], stream=stream)
            _assert_failed_in_stream(rejected, message)
    wrong_scope = await _post(server, full, sandbox="other", previous_response_id=first["id"])
    assert wrong_scope["status"] == "failed"
    completed = await _post(server, full, previous_response_id=first["id"])
    assert completed["status"] == "completed", completed
    assert _texts(completed) == ["first:True", "second:False"]
    replay = await _post(server, full, previous_response_id=first["id"])
    assert replay["status"] == "failed"


@pytest.mark.parametrize("stream", [False, True])
async def test_workflow_mcp_call_carries_issued_approval_request_id(stream: bool) -> None:
    server = _server(lambda request: _build(_McpApproval()), parser=_parse_text)
    first = await _post(server, "docs")
    assert first["status"] == "completed", first
    [approval] = [item for item in first["output"] if item["type"] == "mcp_approval_request"]
    assert approval["id"] != "mcpr-provider-1"
    reply = [{"type": "mcp_approval_response", "approval_request_id": approval["id"], "approve": True}]

    response = await _post_raw(server, reply, previous_response_id=first["id"], stream=stream)

    assert response.status_code == 200, response.text
    if stream:
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        streamed = [
            event["item"]
            for event in events
            if event["type"] in ("response.output_item.added", "response.output_item.done")
            and event["item"]["type"] == "mcp_call"
        ]
        assert [item["approval_request_id"] for item in streamed] == [approval["id"], approval["id"]]
        body = events[-1]["response"]
    else:
        body = response.json()
    assert body["status"] == "completed", body
    [mcp_call] = [item for item in body["output"] if item["type"] == "mcp_call"]
    assert mcp_call["approval_request_id"] == approval["id"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        stored = (
            await client.get(
                f"/responses/{body['id']}",
                params={"agent_session_id": "sandbox"},
                headers={"x-agent-user-id": "user", "x-agent-foundry-call-id": "call"},
            )
        ).json()
    [stored_call] = [item for item in stored["output"] if item["type"] == "mcp_call"]
    assert stored_call["approval_request_id"] == approval["id"]
    assert "internal_metadata" not in stored


@pytest.mark.parametrize("stream", [False, True])
async def test_workflow_denied_approval_is_not_linked_to_an_mcp_call(stream: bool) -> None:
    server = _server(lambda request: _build(_McpApproval()), parser=_parse_text)
    first = await _post(server, "docs")
    [approval] = [item for item in first["output"] if item["type"] == "mcp_approval_request"]
    reply = [{"type": "mcp_approval_response", "approval_request_id": approval["id"], "approve": False}]

    response = await _post_raw(server, reply, previous_response_id=first["id"], stream=stream)

    assert response.status_code == 200, response.text
    if stream:
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert not any(event.get("item", {}).get("type") == "mcp_call" for event in events)
        body = events[-1]["response"]
    else:
        body = response.json()
    assert body["status"] == "completed", body
    assert [item["type"] for item in body["output"]] == ["message"]
    assert approval["id"] not in json.dumps(body["output"])


async def test_partial_conversation_approval_batch_is_rejected_before_claiming_the_checkpoint() -> None:
    server = _server(lambda request: _build(_Approvals()), parser=_parse_text)
    conversation = "conv_partial_approvals"
    first = await _post(server, "/safe", conversation=conversation)
    assert first["status"] == "completed", first
    wire_ids = [item["id"] for item in first["output"] if item["type"] == "mcp_approval_request"]
    full = [
        {"type": "mcp_approval_response", "approval_request_id": wire_ids[0], "approve": False},
        {"type": "mcp_approval_response", "approval_request_id": wire_ids[1], "approve": True},
    ]
    scope = FoundryRequestScope(session_id="sandbox", user_id="user", call_id="call", is_hosted=False)
    head_before, _ = await FoundryWorkflowBindingStore(scope).get_head(conversation, conversation)

    partial = await _post_raw(server, full[1:], conversation=conversation, stream=True)

    _assert_failed_in_stream(partial, "complete pending workflow request batch")
    head_after, _ = await FoundryWorkflowBindingStore(scope).get_head(conversation, conversation)
    assert head_after == head_before
    completed = await _post(server, full, conversation=conversation)
    assert completed["status"] == "completed", completed
    assert _texts(completed) == ["first:False", "second:True"]


async def test_store_false_has_no_durable_native_state_and_cannot_pause() -> None:
    with (
        patch("azure.ai.agentserver.core.storage.FoundryStateStore.get_or_create") as bindings,
        patch("azure.ai.agentserver.core.storage.FoundryStateStore.get_or_create") as checkpoints,
    ):
        response = await _post(_server(), '{"text":"one"}', store=False)
        assert response["status"] == "completed", response
        paused = await _post(_server(lambda request: _build(_Approvals()), parser=_parse_text), "/safe", store=False)
        assert paused["status"] == "failed"
        assert not paused["output"]
        bindings.assert_not_called()
        checkpoints.assert_not_called()


async def test_concurrent_continuations_of_one_response_dispatch_only_one_workflow_turn() -> None:
    executed: list[str] = []

    class _RecordingCounter(Executor):
        def __init__(self) -> None:
            super().__init__("counter")

        @handler
        async def count(self, message: _Ticket, ctx: WorkflowContext[str, _Summary]) -> None:
            executed.append(message.text)
            await ctx.yield_output(_Summary(text=message.text, count=len(executed)))

    server = _server(lambda request: _build(_RecordingCounter()))
    first = await _post(server, '{"text":"one"}')
    assert first["status"] == "completed", first

    both_read = asyncio.Event()
    reads = 0
    original_get_head = FoundryWorkflowBindingStore.get_head

    async def concurrent_get_head(store: FoundryWorkflowBindingStore, *args: Any) -> Any:
        nonlocal reads
        result = await original_get_head(store, *args)
        reads += 1
        if reads == 2:
            both_read.set()
        await asyncio.wait_for(both_read.wait(), timeout=10)
        return result

    with patch.object(FoundryWorkflowBindingStore, "get_head", new=concurrent_get_head):
        results = await asyncio.gather(
            _post(server, '{"text":"left"}', previous_response_id=first["id"], call="call-left"),
            _post(server, '{"text":"right"}', previous_response_id=first["id"], call="call-right"),
        )

    assert sorted(result["status"] for result in results) == ["completed", "failed"]
    assert len(executed) == 2 and executed[0] == "one"


async def test_unsupported_shared_workflow_is_not_cloned_or_unwrapped() -> None:
    graph = _build()
    with pytest.raises(TypeError, match="request-aware factory"):
        _server(graph)
    server = _server(lambda _: graph)
    first = await _post(server, '{"text":"one"}', store=False)
    assert first["status"] == "completed", first
    second = await _post(server, '{"text":"two"}', store=False)
    assert second["status"] == "failed"
    with pytest.raises(TypeError, match="parse_input"):
        cast(Any, ResponsesWorkflowHostServer)(workflow=lambda _: _build())
    with pytest.raises(TypeError, match="agent"):
        cast(Any, ResponsesHostServer)()
    with pytest.raises(TypeError, match="request-aware factory"):
        ResponsesWorkflowHostServer(
            workflow=cast(Any, _build()),
            parse_input=_parse,
            background_recovery=True,
        )


async def test_new_workflow_wrapper_does_not_hide_shared_builder_executors() -> None:
    builder = WorkflowBuilder(name="shared-builder", start_executor=_TypedCounter())
    graphs: list[Workflow] = []

    def create(request: ResponsesRequest) -> Workflow:
        graph = builder.build()
        graphs.append(graph)
        return graph

    server = _server(create)
    first = await _post(server, '{"text":"one"}', store=False)
    second = await _post(server, '{"text":"two"}', store=False)
    assert first["status"] == "completed", first
    assert second["status"] == "failed"
    assert not second["output"]
    assert graphs[0] is not graphs[1]
    assert graphs[0].get_start_executor() is graphs[1].get_start_executor()


@pytest.mark.parametrize("stream", [False, True])
async def test_workflow_host_prefix_preserves_create_and_retrieval_routes(stream: bool) -> None:
    server = _server(prefix="api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        created = await client.post("/api/v1/responses", json={"input": '{"text":"prefixed"}', "stream": stream})
        assert created.status_code == 200
        if stream:
            events = [json.loads(line[6:]) for line in created.text.splitlines() if line.startswith("data: {")]
            result = next(event["response"] for event in events if event["type"] == "response.completed")
        else:
            result = created.json()
        assert result["status"] == "completed", result
        assert result["output"][0]["output"] == {"text": "prefixed", "count": 1}
        stored = await client.get(f"/api/v1/responses/{result['id']}")
        assert stored.status_code == 200
        assert stored.json()["output"] == result["output"]


async def test_pair_write_failure_withholds_tentative_approval_output() -> None:
    server = _server(lambda request: _build(_Approvals()), parser=_parse_text)
    original = HostedWorkflowRun.stage

    async def stage(run: HostedWorkflowRun, snapshot: Any, **kwargs: Any) -> None:
        if any(item["type"] == "mcp_approval_request" for item in snapshot["output"]):
            raise RuntimeError("private-persistence-token")
        await original(run, snapshot, **kwargs)

    with patch.object(HostedWorkflowRun, "stage", stage):
        response = await _post(server, "/safe")
    assert response["status"] == "failed"
    assert not response["output"]
    assert "private-persistence-token" not in json.dumps(response)


async def test_private_executor_error_never_reaches_wire_or_native_logs(caplog: pytest.LogCaptureFixture) -> None:
    class _Fail(Executor):
        def __init__(self) -> None:
            super().__init__("fail")

        @handler
        async def start(self, message: str, ctx: WorkflowContext[str, str]) -> None:
            raise RuntimeError("private-provider-token at /srv/private/path")

    caplog.set_level(logging.ERROR, logger="agent_framework_foundry_hosting_responses._responses_workflow")
    response = await _post(_server(lambda request: _build(_Fail()), parser=_parse_text), "fail")
    assert response["status"] == "failed"
    assert "private-provider-token" not in json.dumps(response)
    assert not any(
        "private-provider-token" in record.getMessage()
        for record in caplog.records
        if record.name.startswith("agent_framework_foundry_hosting")
    )


async def test_shutdown_hooks_chain_with_sdk_drain() -> None:
    calls: list[str] = []

    async def on_shutdown() -> None:
        calls.append("on_shutdown")

    server = _server(on_shutdown=on_shutdown)
    assert server._shutdown_chain is not None  # pyright: ignore[reportPrivateUsage]
    server._shutdown_chain._sdk_handler = AsyncMock(side_effect=lambda: calls.append("sdk"))  # pyright: ignore[reportPrivateUsage]
    server.shutdown_handler(AsyncMock(side_effect=lambda: calls.append("registered")))

    await server._dispatch_shutdown()  # pyright: ignore[reportPrivateUsage]

    assert calls == ["sdk", "on_shutdown", "registered"]


async def test_parser_and_factory_receive_forwarded_client_headers() -> None:
    seen: list[tuple[Mapping[str, str], bool]] = []

    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        seen.append((request.client_headers, request.is_recovery))
        return await _parse_text(request)

    class _Echo(Executor):
        def __init__(self) -> None:
            super().__init__("echo")

        @handler
        async def start(self, message: str, ctx: WorkflowContext[str, str]) -> None:
            await ctx.yield_output(message)

    def factory(request: ResponsesRequest) -> Workflow:
        seen.append((request.client_headers, request.is_recovery))
        return _build(_Echo())

    server = _server(factory, parser=parse)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        response = await client.post(
            "/responses",
            params={"agent_session_id": "sandbox"},
            headers={"x-agent-user-id": "user", "x-agent-foundry-call-id": "call", "x-client-tenant": "contoso"},
            json={"input": "hello", "agent_session_id": "sandbox"},
        )
    assert response.status_code == 200, response.text
    assert seen == [({"x-client-tenant": "contoso"}, False)] * 2


async def test_typed_framework_output_hides_private_provider_continuation() -> None:
    class _Output(Executor):
        def __init__(self) -> None:
            super().__init__("output")

        @handler
        async def start(self, message: str, ctx: WorkflowContext[str, AgentResponse]) -> None:
            await ctx.yield_output(
                AgentResponse(
                    messages=[Message("assistant", [Content.from_text("safe")])],
                    response_id="private-response",
                    raw_representation={"continuation_token": "private-continuation"},
                )
            )

    response = await _post(_server(lambda request: _build(_Output()), parser=_parse_text), "go")
    assert response["status"] == "completed", response
    assert _texts(response) == ["safe"]
    assert "private-continuation" not in json.dumps(response)
    assert "private-response" not in json.dumps(response)


@pytest.mark.parametrize("payload_type", ["message", "message_list", "agent_response", "chat_response"])
async def test_completed_framework_output_preserves_adjacent_cited_text_parts(payload_type: str) -> None:
    class _Output(Executor):
        def __init__(self) -> None:
            super().__init__("output")

        @handler
        async def start(self, message: str, ctx: WorkflowContext[str, Any]) -> None:
            output_message = Message(
                "assistant",
                [
                    Content.from_text("See "),
                    Content.from_text("Python", annotations=[_url_citation(start_index=0, end_index=6)]),
                ],
            )
            if payload_type == "message":
                output: Any = output_message
            elif payload_type == "message_list":
                output = [output_message]
            elif payload_type == "agent_response":
                output = AgentResponse(messages=[output_message])
            else:
                output = ChatResponse(messages=[output_message])
            await ctx.yield_output(output)

    response = await _post(_server(lambda request: _build(_Output()), parser=_parse_text), "go", store=False)

    assert response["status"] == "completed", response
    message = next(item for item in response["output"] if item["type"] == "message")
    assert [part["text"] for part in message["content"]] == ["See ", "Python"]
    assert message["content"][0]["annotations"] == []
    assert message["content"][1]["annotations"] == [_expected_url_citation(start_index=0, end_index=6)]


@pytest.mark.parametrize("payload_type", ["agent_response_update", "chat_response_update"])
async def test_streaming_framework_output_keeps_occurrence_relative_citation_offsets(payload_type: str) -> None:
    class _Output(Executor):
        def __init__(self) -> None:
            super().__init__("output")

        @handler
        async def start(self, message: str, ctx: WorkflowContext[str, Any]) -> None:
            contents = [
                Content.from_text("See "),
                Content.from_text("Python", annotations=[_url_citation(start_index=4, end_index=10)]),
            ]
            if payload_type == "agent_response_update":
                output: Any = AgentResponseUpdate(contents=contents, role="assistant", message_id="message")
            else:
                output = ChatResponseUpdate(contents=contents, role="assistant", message_id="message")
            await ctx.yield_output(output)

    response = await _post(_server(lambda request: _build(_Output()), parser=_parse_text), "go", store=False)

    assert response["status"] == "completed", response
    message = next(item for item in response["output"] if item["type"] == "message")
    assert [part["text"] for part in message["content"]] == ["See Python"]
    assert message["content"][0]["annotations"] == [_expected_url_citation(start_index=4, end_index=10)]


@pytest.mark.parametrize("stored", [False, True])
async def test_native_workflow_attaches_tool_sources_only_to_final_answer(stored: bool) -> None:
    def create(request: ResponsesRequest) -> Workflow:
        source = _CitationWorkflowExecutor()
        return WorkflowBuilder(name="citation-workflow", start_executor=source).add_edge(source, source).build()

    server = _server(create, parser=_parse_count)
    response = await _post(server, "1", store=stored)

    assert response["status"] == "completed", response
    messages = [item for item in response["output"] if item["type"] == "message"]
    assert [item["content"][0]["text"] for item in messages] == ["Checking.", "Final answer"]
    assert messages[0]["content"][0]["annotations"] == []
    assert messages[1]["content"][0]["annotations"] == _expected_source_citations("Final answer")
    assert "_foundry_pending_url_citations" not in response.get("internal_metadata", {})


async def test_native_workflow_streams_final_sources_consistently() -> None:
    def create(request: ResponsesRequest) -> Workflow:
        source = _CitationWorkflowExecutor()
        return WorkflowBuilder(name="citation-stream", start_executor=source).add_edge(source, source).build()

    server = _server(create, parser=_parse_count)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        response = await client.post("/responses", json={"input": "1", "store": False, "stream": True})

    assert response.status_code == 200
    events = [
        json.loads(line[5:].strip())
        for line in response.text.splitlines()
        if line.startswith("data:") and line[5:].strip() != "[DONE]"
    ]
    expected = _expected_source_citations("Final answer")
    assert [event["annotation"] for event in events if event["type"] == "response.output_text.annotation.added"] == (
        expected
    )
    done = [event for event in events if event["type"] == "response.content_part.done"]
    assert [event["part"]["annotations"] for event in done] == [[], expected]
    completed = next(event["response"] for event in events if event["type"] == "response.completed")
    messages = [item for item in completed["output"] if item["type"] == "message"]
    assert messages[-1]["content"][0]["annotations"] == expected


@pytest.mark.parametrize("tool_name", ["file_search", "web_search"])
@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_native_search_spans_workflow_flushes(
    tool_name: Literal["file_search", "web_search"], structured: bool, stream: bool, stored: bool
) -> None:
    server = _server(lambda request: _native_search_workflow(tool_name, structured=structured), parser=_parse_count)
    response = await _post_raw(server, "1", store=stored, stream=stream)
    body, events = _read_citation_response(response, stream=stream)

    assert body["status"] == "completed", body
    expected_type = f"{tool_name}_call"
    assert [item["type"] for item in body["output"]] == (["structured_outputs"] if structured else []) + [expected_type]
    item = body["output"][-1]
    assert item["status"] == "completed"
    if tool_name == "file_search":
        assert item["queries"] == [_NATIVE_SEARCH_QUERY]
        assert item["results"] == [_NATIVE_SEARCH_RESULT]
    else:
        assert item["action"] == {"type": "search", "query": _NATIVE_SEARCH_QUERY}
    if stream:
        added = [
            event
            for event in events
            if event["type"] == "response.output_item.added" and event["item"]["type"] == expected_type
        ]
        done = [
            event
            for event in events
            if event["type"] == "response.output_item.done" and event["item"]["type"] == expected_type
        ]
        assert len(added) == len(done) == 1
        assert done[0]["item"]["status"] == "completed"


@pytest.mark.parametrize("tool_name", ["file_search", "web_search"])
async def test_unmatched_native_search_is_finalized_at_workflow_terminal(
    tool_name: Literal["file_search", "web_search"],
) -> None:
    server = _server(lambda request: _native_search_workflow(tool_name, unmatched=True), parser=_parse_count)

    body = await _post(server, "1", store=True)

    assert body["status"] == "completed", body
    assert [item["type"] for item in body["output"]] == [f"{tool_name}_call"]
    assert body["output"][0]["status"] == "incomplete"


@pytest.mark.parametrize("tool_name", ["file_search", "web_search"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_workflow_failure_finalizes_committed_search_but_withholds_failed_superstep(
    tool_name: Literal["file_search", "web_search"], stream: bool, stored: bool
) -> None:
    server = _server(lambda request: _native_search_workflow(tool_name, fail_after_call=True), parser=_parse_count)

    response = await _post_raw(server, "1", store=stored, stream=stream)
    body, events = _read_citation_response(response, stream=stream)

    assert body["status"] == "failed", body
    assert [item["type"] for item in body["output"]] == [f"{tool_name}_call"]
    assert body["output"][0]["status"] == "incomplete"
    if stream:
        done = [
            event
            for event in events
            if event["type"] == "response.output_item.done" and event["item"]["type"] == f"{tool_name}_call"
        ]
        assert len(done) == 1
        assert done[0]["item"]["status"] == "incomplete"


async def test_pending_native_search_survives_workflow_shutdown_and_recovery(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTSERVER_STATE_ROOT", str(tmp_path))
    effects: list[int] = []
    gate = asyncio.Event()
    server = _server(
        lambda request: _native_search_workflow("file_search", effects=effects, result_gate=gate),
        parser=lambda request: WorkflowTurn(input=1),
        response_store=FileResponseStore(storage_dir=tmp_path / "responses"),
        background_recovery=True,
    )
    request = CreateResponse(input="1", store=True, background=True)
    context = ResponseContext(response_id=IdGenerator.new_id("resp"), mode_flags=MagicMock())
    platform = FoundryAgentRequestContext(session_id="sandbox", user_id="user", call_id="call")
    token = set_request_context(platform)
    try:
        with (
            patch.object(_SignalledIterator, "__anext__", new=_interrupt_after_workflow_event(signal=context.shutdown)),
            patch.object(ResponseContext, "exit_for_recovery", new=AsyncMock(side_effect=ResponseExitForRecovery())),
            pytest.raises(ResponseExitForRecovery),
        ):
            await _collect_workflow_events(server, request, context, asyncio.Event())

        binding_store = FoundryWorkflowBindingStore(FoundryRequestScope("sandbox", "user", "call", False))
        record, _ = await binding_store.get_response(context.response_id)
        assert record is not None and record.snapshot is not None
        assert record.snapshot["output"] == []
        assert len(record.snapshot["internal_metadata"]["_foundry_pending_search_calls"]) == 1
        assert effects == [1]

        gate.set()
        recovered = ResponseContext(response_id=context.response_id, mode_flags=MagicMock())
        recovered.is_recovery = True
        events = await _collect_workflow_events(server, request, recovered, asyncio.Event())
        completed = next(
            event["response"]
            for event in events
            if isinstance(event, Mapping) and event.get("type") == "response.completed"
        )
        assert effects == [1, 0]
        assert [item["type"] for item in completed["output"]] == ["file_search_call"]
        assert completed["output"][0]["queries"] == [_NATIVE_SEARCH_QUERY]
        assert completed["output"][0]["results"] == [_NATIVE_SEARCH_RESULT]
        assert "_foundry_pending_search_calls" not in completed.get("internal_metadata", {})
    finally:
        gate.set()
        reset_request_context(token)


@pytest.mark.parametrize("output_first", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("output_shape", ["message", "chunked", "compound", "empty_part"])
async def test_terminal_output_receives_sources_in_either_event_order(
    output_first: bool,
    stream: bool,
    stored: bool,
    output_shape: Literal["message", "chunked", "compound", "empty_part"],
) -> None:
    server = _server(
        lambda request: _ordered_citation_workflow(output_first=output_first, output_shape=output_shape),
        parser=_parse_count,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        response = await client.post("/responses", json={"input": "1", "store": stored, "stream": stream})
        assert response.status_code == 200
        if stream:
            events = [
                json.loads(line[5:].strip())
                for line in response.text.splitlines()
                if line.startswith("data:") and line[5:].strip() != "[DONE]"
            ]
            result = next(event["response"] for event in events if event["type"] == "response.completed")
            streamed_final = next(
                item
                for item in result["output"]
                if item["type"] == "message" and item["content"][0]["text"] == "Final answer"
            )
            expected_streamed = _expected_source_citations("Final answer")
            annotations = [event for event in events if event["type"] == "response.output_text.annotation.added"]
            assert [event["annotation"] for event in annotations] == expected_streamed
            assert all(event["item_id"] == streamed_final["id"] for event in annotations)
            part_done = next(
                event
                for event in events
                if event["type"] == "response.content_part.done" and event["item_id"] == streamed_final["id"]
            )
            assert part_done["part"]["annotations"] == expected_streamed
            assert events.index(annotations[-1]) < events.index(part_done)
        else:
            result = response.json()
        if stored:
            persisted = await client.get(f"/responses/{result['id']}")
            assert persisted.status_code == 200
            assert persisted.json()["output"] == result["output"]

    assert result["status"] == "completed", result
    messages = [item for item in result["output"] if item["type"] == "message"]
    expected_order = ["Final answer", "Checking."] if output_first else ["Checking.", "Final answer"]
    assert [item["content"][0]["text"] for item in messages] == expected_order
    final = next(item for item in messages if item["content"][0]["text"] == "Final answer")
    intermediate = next(item for item in messages if item["content"][0]["text"] == "Checking.")
    expected = _expected_source_citations("Final answer")
    assert final["content"][0]["annotations"] == expected
    assert intermediate["content"][0]["annotations"] == []


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stored", [False, True])
async def test_final_text_receives_sources_before_later_structured_output(stream: bool, stored: bool) -> None:
    server = _server(lambda request: _build(_TextThenStructuredExecutor()), parser=_parse_text)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        result, events = _read_citation_response(
            await client.post("/responses", json={"input": "go", "store": stored, "stream": stream}), stream=stream
        )
    assert result["status"] == "completed", result
    assert [item["type"] for item in result["output"]] == ["function_call_output", "message", "structured_outputs"]
    assert result["output"][-1]["output"] == {"result": "complete"}
    expected = _expected_source_citations("Final answer")
    assert result["output"][1]["content"][0]["annotations"] == expected
    if stream:
        assert [
            event["annotation"] for event in events if event["type"] == "response.output_text.annotation.added"
        ] == (expected)
        added = [event["item"]["type"] for event in events if event["type"] == "response.output_item.added"]
        assert added == ["function_call_output", "message", "structured_outputs"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("approval", [False, True])
@pytest.mark.parametrize("named_conversation", [False, True])
async def test_paused_workflow_preserves_sources_for_exact_continuation(
    stream: bool, approval: bool, named_conversation: bool
) -> None:
    server = _server(lambda request: _build(_PausedCitationExecutor(approval=approval)), parser=_parse_text)
    conversation = {"conversation": IdGenerator.new_id("conv")} if named_conversation else {}
    payload = {"agent_session_id": "sandbox", "stream": stream, "store": True}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server),
        base_url="http://test",
        params={"agent_session_id": "sandbox"},
        headers={"x-agent-user-id": "user", "x-agent-foundry-call-id": "call"},
    ) as client:
        first, first_events = _read_citation_response(
            await client.post("/responses", json={**payload, **conversation, "input": "cited"}), stream=stream
        )
        assert first["status"] == "completed", first
        assert _texts(first) == ["Checking."]
        interim = next(item for item in first["output"] if item["type"] == "message")
        assert interim["content"][0]["annotations"] == []
        assert not any(event["type"] == "response.output_text.annotation.added" for event in first_events)
        persisted = await client.get(f"/responses/{first['id']}")
        assert persisted.status_code == 200
        assert persisted.json()["output"] == first["output"]
        continuation = conversation or {"previous_response_id": first["id"]}
        reply = _citation_reply(first, approval=approval)
        wrong_scope, _ = _read_citation_response(
            await client.post(
                "/responses",
                headers={"x-agent-user-id": "other"},
                json={**payload, **continuation, "input": reply},
            ),
            stream=stream,
        )
        assert wrong_scope["status"] == "failed"
        assert not wrong_scope["output"]

        unrelated_conversation = {"conversation": IdGenerator.new_id("conv")} if named_conversation else {}
        unrelated, _ = _read_citation_response(
            await client.post("/responses", json={**payload, **unrelated_conversation, "input": "uncited"}),
            stream=stream,
        )
        unrelated_continuation = unrelated_conversation or {"previous_response_id": unrelated["id"]}
        unrelated_final, _ = _read_citation_response(
            await client.post(
                "/responses",
                json={
                    **payload,
                    **unrelated_continuation,
                    "input": _citation_reply(unrelated, approval=approval),
                },
            ),
            stream=stream,
        )
        assert unrelated_final["status"] == "completed", unrelated_final
        assert _texts(unrelated_final) == ["Final answer"]
        assert unrelated_final["output"][0]["content"][0]["annotations"] == []

        final, final_events = _read_citation_response(
            await client.post("/responses", json={**payload, **continuation, "input": reply}), stream=stream
        )
        assert final["status"] == "completed", final
        assert _texts(final) == ["Final answer"]
        expected = _expected_source_citations("Final answer")
        assert final["output"][0]["content"][0]["annotations"] == expected
        assert [
            event["annotation"] for event in final_events if event["type"] == "response.output_text.annotation.added"
        ] == (expected if stream else [])


@pytest.mark.parametrize(("sources", "expected_count"), [("many", 100), ("large", 3)])
async def test_paused_workflow_source_limits_survive_continuation(
    sources: Literal["many", "large"], expected_count: int
) -> None:
    server = _server(lambda request: _build(_PausedCitationExecutor(sources=sources)), parser=_parse_text)
    first = await _post(server, "cited")
    final = await _post(server, _citation_reply(first, approval=False), previous_response_id=first["id"])
    assert final["status"] == "completed", final
    annotations = final["output"][0]["content"][0]["annotations"]
    assert len(annotations) == expected_count
    assert sum(len(item["url"].encode()) + len(item["title"].encode()) for item in annotations) <= 64 * 1024


async def test_native_workflow_discards_sources_without_a_final_answer() -> None:
    def create(request: ResponsesRequest) -> Workflow:
        source = _CitationWorkflowExecutor(final_text=None)
        return WorkflowBuilder(name="citation-no-answer", start_executor=source).add_edge(source, source).build()

    committed: list[dict[str, Any]] = []
    original = HostedWorkflowRun.commit

    async def commit(run: HostedWorkflowRun, snapshot: Any = None) -> None:
        committed.append(snapshot)
        await original(run, snapshot)

    with patch.object(HostedWorkflowRun, "commit", commit):
        response = await _post(_server(create, parser=_parse_count), "1")

    assert response["status"] == "completed", response
    message = next(item for item in response["output"] if item["type"] == "message")
    assert message["content"][0]["annotations"] == []
    assert "_foundry_pending_url_citations" not in committed[-1].get("internal_metadata", {})


async def test_native_workflow_does_not_cite_terminal_intermediate_output() -> None:
    def create(request: ResponsesRequest) -> Workflow:
        source = _CitationWorkflowExecutor()
        return (
            WorkflowBuilder(
                name="citation-intermediate",
                start_executor=source,
                output_from=[],
                intermediate_output_from="all",
            )
            .add_edge(source, source)
            .build()
        )

    response = await _post(_server(create, parser=_parse_count), "1", store=False)

    assert response["status"] == "completed", response
    messages = [item for item in response["output"] if item["type"] == "message"]
    assert [item["content"][0]["annotations"] for item in messages] == [[], []]


async def test_native_workflow_recovers_pending_sources(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTSERVER_SHUTDOWN_GRACE_SECONDS", "0.1")
    started, release, stopped, paired = (asyncio.Event() for _ in range(4))

    def create(request: ResponsesRequest) -> Workflow:
        source = _CitationWorkflowExecutor(started, release, stopped)
        return WorkflowBuilder(name="citation-recovery", start_executor=source).add_edge(source, source).build()

    provider = FileResponseStore(storage_dir=tmp_path / "responses")
    options: dict[str, Any] = {"background_recovery": True, "shutdown_grace_period_seconds": 1}
    server = _server(create, parser=_parse_count, response_store=provider, **options)
    original = HostedWorkflowRun.stage

    async def stage(run: HostedWorkflowRun, snapshot: Any, **kwargs: Any) -> None:
        await original(run, snapshot, **kwargs)
        if snapshot.get("internal_metadata", {}).get("_foundry_pending_url_citations"):
            paired.set()

    try:
        with patch.object(HostedWorkflowRun, "stage", stage):
            async with (
                server.router.lifespan_context(server),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client,
            ):
                pending = await client.post(
                    "/responses",
                    json={"input": "1", "agent_session_id": "sandbox", "store": True, "background": True},
                )
                assert pending.status_code == 200
                response_id = pending.json()["id"]
                await asyncio.wait_for(started.wait(), timeout=3)
                await asyncio.wait_for(paired.wait(), timeout=3)
        assert stopped.is_set()
        release.set()
        restarted = _server(create, parser=_parse_count, response_store=provider, **options)
        async with (
            restarted.router.lifespan_context(restarted),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted), base_url="http://test") as client,
        ):
            result = await _poll(client, response_id)
        assert result["status"] == "completed", result
        messages = [item for item in result["output"] if item["type"] == "message"]
        assert [item["content"][0]["text"] for item in messages] == ["Checking.", "Final answer"]
        assert messages[0]["content"][0]["annotations"] == []
        assert messages[1]["content"][0]["annotations"] == _expected_source_citations("Final answer")
    finally:
        release.set()


@pytest.mark.parametrize("initial_step", [0, 1])
async def test_shutdown_pairs_completed_superstep_before_recovery(
    initial_step: int, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTSERVER_STATE_ROOT", str(tmp_path))
    effects: list[int] = []
    stages: list[Mapping[str, Any]] = []
    final_gate = asyncio.Event()
    if initial_step == 0:
        final_gate.set()
    server = _server(
        lambda request: _recoverable_citation_workflow(effects, final_gate),
        parser=lambda request: WorkflowTurn(input=initial_step),
        response_store=FileResponseStore(storage_dir=tmp_path / "responses"),
        background_recovery=True,
    )
    request = CreateResponse(input="ignored", store=True, background=True)
    context = ResponseContext(response_id=IdGenerator.new_id("resp"), mode_flags=MagicMock())
    cancellation = asyncio.Event()
    platform = FoundryAgentRequestContext(session_id="sandbox", user_id="user", call_id="call")
    token = set_request_context(platform)
    try:
        with (
            patch.object(_SignalledIterator, "__anext__", new=_interrupt_after_workflow_event(signal=context.shutdown)),
            patch.object(HostedWorkflowRun, "stage", new=_record_workflow_stages(stages)),
            patch.object(ResponseContext, "exit_for_recovery", new=AsyncMock(side_effect=ResponseExitForRecovery())),
            pytest.raises(ResponseExitForRecovery),
        ):
            await _collect_workflow_events(server, request, context, cancellation)

        binding_store = FoundryWorkflowBindingStore(FoundryRequestScope("sandbox", "user", "call", False))
        record, _ = await binding_store.get_response(context.response_id)
        assert record is not None and record.status == "active"
        assert record.binding.checkpoint_id is not None
        assert record.snapshot is not None
        assert _texts(record.snapshot) == [f"Step {initial_step}"]
        assert sum(_texts(dict(stage)) == [f"Step {initial_step}"] for stage in stages) == 1
        if initial_step == 0:
            message = next(item for item in record.snapshot["output"] if item["type"] == "message")
            assert message["content"][0]["annotations"] == _expected_source_citations("Step 0")

        final_gate.set()
        recovered = ResponseContext(response_id=context.response_id, mode_flags=MagicMock())
        recovered.is_recovery = True
        events = await _collect_workflow_events(server, request, recovered, asyncio.Event())
        completed = next(
            event["response"]
            for event in events
            if isinstance(event, Mapping) and event.get("type") == "response.completed"
        )
        assert _texts(completed) == [f"Step {step}" for step in range(initial_step, -1, -1)]
        assert effects == list(range(initial_step, -1, -1))
        final = next(
            item for item in completed["output"] if item["type"] == "message" and item["content"][0]["text"] == "Step 0"
        )
        assert final["content"][0]["annotations"] == _expected_source_citations("Step 0")
    finally:
        final_gate.set()
        reset_request_context(token)


@pytest.mark.parametrize("approval", [False, True])
async def test_shutdown_at_pending_request_preserves_sources_through_recovery_and_resume(
    approval: bool, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTSERVER_STATE_ROOT", str(tmp_path))
    server = _server(
        lambda request: _build(_PausedCitationExecutor(approval=approval)),
        parser=_parse_text,
        response_store=FileResponseStore(storage_dir=tmp_path / "responses"),
        background_recovery=True,
    )
    request = CreateResponse(input="cited", store=True, background=True)
    context = ResponseContext(response_id=IdGenerator.new_id("resp"), mode_flags=MagicMock())
    token = set_request_context(FoundryAgentRequestContext(session_id="sandbox", user_id="user", call_id="call"))
    try:
        with (
            patch.object(
                context,
                "get_input_items",
                new=AsyncMock(
                    return_value=[
                        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "cited"}]}
                    ]
                ),
            ),
            patch.object(_SignalledIterator, "__anext__", new=_interrupt_after_workflow_event(signal=context.shutdown)),
            patch.object(ResponseContext, "exit_for_recovery", new=AsyncMock(side_effect=ResponseExitForRecovery())),
            pytest.raises(ResponseExitForRecovery),
        ):
            await _collect_workflow_events(server, request, context, asyncio.Event())
        binding_store = FoundryWorkflowBindingStore(FoundryRequestScope("sandbox", "user", "call", False))
        record, _ = await binding_store.get_response(context.response_id)
        assert record is not None and record.status == "active" and record.snapshot is not None
        interim = next(item for item in record.snapshot["output"] if item["type"] == "message")
        assert interim["content"][0]["annotations"] == []
        assert len(record.snapshot["internal_metadata"]["_foundry_pending_url_citations"]) == 2

        recovered = ResponseContext(response_id=context.response_id, mode_flags=MagicMock())
        recovered.is_recovery = True
        events = await _collect_workflow_events(server, request, recovered, asyncio.Event())
        paused = next(
            event["response"]
            for event in events
            if isinstance(event, Mapping) and event.get("type") == "response.completed"
        )
        assert _texts(paused) == ["Checking."]
        assert not any(
            isinstance(event, Mapping) and event.get("type") == "response.output_text.annotation.added"
            for event in events
        )
        resumed = ResponseContext(response_id=IdGenerator.new_id("resp"), mode_flags=MagicMock())
        reply = _citation_reply(paused, approval=approval)
        with patch.object(resumed, "get_input_items", new=AsyncMock(return_value=reply)):
            events = await _collect_workflow_events(
                server,
                CreateResponse(input=reply, store=True, previous_response_id=context.response_id),
                resumed,
                asyncio.Event(),
            )
        final = next(
            event["response"]
            for event in events
            if isinstance(event, Mapping) and event.get("type") == "response.completed"
        )
        assert _texts(final) == ["Final answer"]
        assert final["output"][0]["content"][0]["annotations"] == _expected_source_citations("Final answer")
    finally:
        reset_request_context(token)


@pytest.mark.parametrize("interruption", ["cancel_signal", "cancelled", "error", "incomplete"])
async def test_interruption_stages_only_completed_supersteps(
    interruption: str, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTSERVER_STATE_ROOT", str(tmp_path))
    effects: list[int] = []
    stages: list[Mapping[str, Any]] = []
    final_gate = asyncio.Event()
    server = _server(
        lambda request: _recoverable_citation_workflow(effects, final_gate),
        parser=lambda request: WorkflowTurn(input=1),
        response_store=FileResponseStore(storage_dir=tmp_path / "responses"),
        background_recovery=True,
    )
    request = CreateResponse(input="ignored", store=True, background=True)
    context = ResponseContext(response_id=IdGenerator.new_id("resp"), mode_flags=MagicMock())
    cancellation = asyncio.Event()
    failure: BaseException | None = None
    if interruption == "cancelled":
        failure = asyncio.CancelledError()
    elif interruption in ("error", "incomplete"):
        failure = RuntimeError("interrupted workflow")
    trigger = _interrupt_after_workflow_event(
        event_type="output" if interruption == "incomplete" else "superstep_completed",
        signal=cancellation if interruption == "cancel_signal" else None,
        failure=failure,
    )
    token = set_request_context(FoundryAgentRequestContext(session_id="sandbox", user_id="user", call_id="call"))
    try:
        with (
            patch.object(_SignalledIterator, "__anext__", new=trigger),
            patch.object(HostedWorkflowRun, "stage", new=_record_workflow_stages(stages)),
        ):
            if interruption == "cancelled":
                with pytest.raises(asyncio.CancelledError):
                    await _collect_workflow_events(server, request, context, cancellation)
            else:
                events = await _collect_workflow_events(server, request, context, cancellation)
                if interruption in ("error", "incomplete"):
                    assert any(
                        isinstance(event, Mapping) and event.get("type") == "response.failed" for event in events
                    )

        binding_store = FoundryWorkflowBindingStore(FoundryRequestScope("sandbox", "user", "call", False))
        record, _ = await binding_store.get_response(context.response_id)
        assert record is not None and record.status == "blocked" and record.snapshot is not None
        expected = [] if interruption == "incomplete" else ["Step 1"]
        assert _texts(record.snapshot) == expected
        assert sum(_texts(dict(stage)) == ["Step 1"] for stage in stages) == (0 if interruption == "incomplete" else 1)
    finally:
        final_gate.set()
        reset_request_context(token)


@pytest.mark.parametrize("cancellation", ["asyncio", "anyio"])
async def test_cancellation_during_stage_preserves_the_completed_pair(
    cancellation: str, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTSERVER_STATE_ROOT", str(tmp_path))
    effects: list[int] = []
    final_gate, started, release = (asyncio.Event() for _ in range(3))
    final_gate.set()
    server = _server(
        lambda request: _recoverable_citation_workflow(effects, final_gate),
        parser=lambda request: WorkflowTurn(input=0),
        response_store=FileResponseStore(storage_dir=tmp_path / "responses"),
        background_recovery=True,
    )
    request = CreateResponse(input="ignored", store=True, background=True)
    context = ResponseContext(response_id=IdGenerator.new_id("resp"), mode_flags=MagicMock())
    token = set_request_context(FoundryAgentRequestContext(session_id="sandbox", user_id="user", call_id="call"))
    try:
        with patch.object(HostedWorkflowRun, "stage", new=_gate_workflow_stage(started, release)):
            if cancellation == "asyncio":
                task = asyncio.create_task(_collect_workflow_events(server, request, context, asyncio.Event()))
                try:
                    await asyncio.wait_for(started.wait(), timeout=3)
                    task.cancel()
                    await asyncio.sleep(0)
                    task.cancel()
                    release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                finally:
                    release.set()
                    if not task.done():
                        task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task
            else:
                release_handle: asyncio.TimerHandle | None = None
                try:
                    async with anyio.create_task_group() as group:
                        group.start_soon(_collect_workflow_events, server, request, context, asyncio.Event())
                        await asyncio.wait_for(started.wait(), timeout=3)
                        group.cancel_scope.cancel()
                        release_handle = asyncio.get_running_loop().call_later(0.01, release.set)
                finally:
                    if release_handle is not None:
                        release_handle.cancel()
                    release.set()
        binding_store = FoundryWorkflowBindingStore(FoundryRequestScope("sandbox", "user", "call", False))
        record, _ = await binding_store.get_response(context.response_id)
        assert record is not None and record.status == "blocked" and record.snapshot is not None
        assert _texts(record.snapshot) == ["Step 0"]
        assert effects == [0]
    finally:
        reset_request_context(token)


async def test_failed_stage_is_not_retried_after_the_pair_was_saved(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTSERVER_STATE_ROOT", str(tmp_path))
    effects: list[int] = []
    attempts: list[Mapping[str, Any]] = []
    final_gate = asyncio.Event()
    final_gate.set()
    server = _server(
        lambda request: _recoverable_citation_workflow(effects, final_gate),
        parser=lambda request: WorkflowTurn(input=0),
        response_store=FileResponseStore(storage_dir=tmp_path / "responses"),
        background_recovery=True,
    )
    request = CreateResponse(input="ignored", store=True, background=True)
    context = ResponseContext(response_id=IdGenerator.new_id("resp"), mode_flags=MagicMock())
    token = set_request_context(FoundryAgentRequestContext(session_id="sandbox", user_id="user", call_id="call"))
    try:
        with patch.object(HostedWorkflowRun, "stage", new=_fail_after_workflow_stage(attempts)):
            events = await _collect_workflow_events(server, request, context, asyncio.Event())
        assert any(isinstance(event, Mapping) and event.get("type") == "response.failed" for event in events)
        assert not any(
            isinstance(event, Mapping) and event.get("type") == "response.output_item.added" for event in events
        )
        assert len(attempts) == 1
        binding_store = FoundryWorkflowBindingStore(FoundryRequestScope("sandbox", "user", "call", False))
        record, _ = await binding_store.get_response(context.response_id)
        assert record is not None and record.status == "blocked" and record.snapshot is not None
        assert _texts(record.snapshot) == ["Step 0"]
    finally:
        reset_request_context(token)


async def test_native_agent_executor_applies_options_without_mutating_defaults_or_double_keywords() -> None:
    calls: list[dict[str, Any]] = []
    lifecycle: list[str] = []
    agents: list[Agent[Any]] = []

    def create(request: ResponsesRequest) -> Workflow:
        agent = Agent(
            client=_RecordingClient(calls, lifecycle),
            name="model",
            default_options=cast(ChatOptions[Any], {"temperature": 0.2, "store": True}),
        )
        agents.append(agent)
        return _build(AgentExecutor(agent, id="model"))

    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        options = {"temperature": request.options["temperature"]}
        if request.options.get("max_tokens") is not None:
            options["max_tokens"] = request.options["max_tokens"]
        return WorkflowTurn(input=[Message("user", request.get_input_text() or "")], client_kwargs={"options": options})

    server = _server(create, parser=parse)
    first = await _post(server, "one", temperature=0.7, max_output_tokens=12, store=True)
    assert first["status"] == "completed", first
    second = await _post(server, "two", temperature=0.4, store=False, call="call-two")
    assert second["status"] == "completed", second
    assert [call["options"]["store"] for call in calls] == [False, False]
    assert [call["options"]["temperature"] for call in calls] == [0.7, 0.4]
    assert calls[0]["options"]["max_tokens"] == 12
    assert all(
        agent.default_options["temperature"] == 0.2 and agent.default_options["store"] is True for agent in agents
    )
    assert lifecycle == ["open", "close", "open", "close"]
    assert "private-provider-id" not in json.dumps(first)
    assert all("options" not in call["kwargs"] for call in calls)


@pytest.mark.parametrize("background", [False, True])
async def test_native_workflow_rejects_agent_default_provider_background(
    background: bool, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[dict[str, Any]] = []

    def create(request: ResponsesRequest) -> Workflow:
        agent = Agent(
            client=_RecordingClient(calls, []),
            name="model",
            default_options=cast(ChatOptions[Any], {"background": True}),
        )
        return _build(AgentExecutor(agent, id="model"))

    server = _server(create, parser=_parse_text)
    caplog.set_level(logging.ERROR, logger="agent_framework_foundry_hosting_responses._responses_workflow")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        response = await client.post(
            "/responses",
            json={"input": "hello", "agent_session_id": "sandbox", "store": True, "background": background},
        )
        result = await _poll(client, response.json()["id"]) if background else response.json()

    assert result["status"] == "failed", result
    assert "input validation (ValueError)" in caplog.text
    assert calls == []


async def test_workflow_recovery_calls_the_factory_again_and_not_the_parser(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTSERVER_STATE_ROOT", str(tmp_path))
    effects: list[int] = []
    final_gate = asyncio.Event()
    built: list[bool] = []
    parsed: list[bool] = []

    def create(request: ResponsesRequest) -> Workflow:
        built.append(request.is_recovery)
        return _recoverable_citation_workflow(effects, final_gate)

    def parse(request: ResponsesRequest) -> WorkflowTurn[int]:
        parsed.append(request.is_recovery)
        return WorkflowTurn(input=1)

    server = _server(
        create,
        parser=parse,
        response_store=FileResponseStore(storage_dir=tmp_path / "responses"),
        background_recovery=True,
    )
    request = CreateResponse(input="ignored", store=True, background=True)
    context = ResponseContext(response_id=IdGenerator.new_id("resp"), mode_flags=MagicMock())
    token = set_request_context(FoundryAgentRequestContext(session_id="sandbox", user_id="user", call_id="call"))
    try:
        with (
            patch.object(_SignalledIterator, "__anext__", new=_interrupt_after_workflow_event(signal=context.shutdown)),
            patch.object(ResponseContext, "exit_for_recovery", new=AsyncMock(side_effect=ResponseExitForRecovery())),
            pytest.raises(ResponseExitForRecovery),
        ):
            await _collect_workflow_events(server, request, context, asyncio.Event())

        final_gate.set()
        recovered = ResponseContext(response_id=context.response_id, mode_flags=MagicMock())
        recovered.is_recovery = True
        events = await _collect_workflow_events(server, request, recovered, asyncio.Event())

        completed = next(
            event["response"]
            for event in events
            if isinstance(event, Mapping) and event.get("type") == "response.completed"
        )
        assert _texts(completed) == ["Step 1", "Step 0"]
        assert effects == [1, 0]
        # The factory builds a fresh workflow for the recovery and is told so.
        assert built == [False, True]
        # The checkpoint holds the turn and its options, so the parser does not run again.
        assert parsed == [False]
    finally:
        final_gate.set()
        reset_request_context(token)


@pytest.mark.parametrize("limit", [None, 64])
async def test_response_over_the_stored_output_limit_completes_and_the_workflow_continues(limit: int | None) -> None:
    server = _server() if limit is None else _server(max_stored_output_bytes=limit)

    first = await _post(server, '{"text":"one"}')

    # The caller gets the full output with either limit.
    assert first["status"] == "completed", first
    assert first["output"][0]["output"] == {"text": "one", "count": 1}
    store = FoundryWorkflowBindingStore(FoundryRequestScope("sandbox", "user", "call", False))
    record, _ = await store.get_response(first["id"])
    assert record is not None and record.status == "completed" and record.snapshot is not None
    assert record.snapshot["id"] == first["id"]
    if limit is None:
        assert record.snapshot["output"]
    else:
        # Past the limit the record keeps the identity and the internal metadata, not the output.
        assert set(record.snapshot) <= {"id", "internal_metadata", "output_omitted"}
        assert record.snapshot["output_omitted"] is True

    second = await _post(server, '{"text":"two"}', previous_response_id=first["id"])
    assert second["status"] == "completed", second
    assert second["output"][0]["output"] == {"text": "two", "count": 2}


@pytest.mark.parametrize("state", ["interrupted", "completed"])
async def test_recovery_without_stored_output_fails_the_response_and_keeps_a_completed_turn(
    state: str, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTSERVER_STATE_ROOT", str(tmp_path))
    server = _server(
        # The direct handler calls below carry no input items, so the parser supplies the input.
        parser=lambda request: WorkflowTurn(input=_Ticket(text="turn")),
        response_store=FileResponseStore(storage_dir=tmp_path / "responses"),
        background_recovery=True,
        max_stored_output_bytes=64,
    )
    request = CreateResponse(input="ignored", store=True, background=True)
    context = ResponseContext(response_id=IdGenerator.new_id("resp"), mode_flags=MagicMock())
    store = FoundryWorkflowBindingStore(FoundryRequestScope("sandbox", "user", "call", False))
    token = set_request_context(FoundryAgentRequestContext(session_id="sandbox", user_id="user", call_id="call"))
    try:
        if state == "interrupted":
            with (
                patch.object(
                    _SignalledIterator, "__anext__", new=_interrupt_after_workflow_event(signal=context.shutdown)
                ),
                patch.object(
                    ResponseContext, "exit_for_recovery", new=AsyncMock(side_effect=ResponseExitForRecovery())
                ),
                pytest.raises(ResponseExitForRecovery),
            ):
                await _collect_workflow_events(server, request, context, asyncio.Event())
            record, _ = await store.get_response(context.response_id)
            assert record is not None and record.status == "active"
        else:
            events = await _collect_workflow_events(server, request, context, asyncio.Event())
            assert events[-1]["type"] == "response.completed"
            record, _ = await store.get_response(context.response_id)
            assert record is not None and record.status == "completed"
            # Restore the stored state of a process that stopped between the record write and the head write.
            head, etag = await store.get_head(context.response_id, None)
            assert head is not None
            await store.save_head(
                WorkflowHead(head.lineage_id, None, None, context.response_id, record.owner), expected_etag=etag
            )
        assert record.snapshot is not None and record.snapshot["output_omitted"] is True

        recovered = ResponseContext(response_id=context.response_id, mode_flags=MagicMock())
        recovered.is_recovery = True
        events = await _collect_workflow_events(server, request, recovered, asyncio.Event())

        failed = next(event for event in events if isinstance(event, Mapping) and event["type"] == "response.failed")
        assert failed["response"]["error"]["code"] == "server_error"
        assert "max_stored_output_bytes" in failed["response"]["error"]["message"]
        head, _ = await store.get_head(context.response_id, None)
        assert head is not None
        if state == "interrupted":
            # The output so far is gone, so the turn cannot continue: the lineage is blocked as for any failed turn.
            assert "Start a fresh workflow lineage" in failed["response"]["error"]["message"]
            assert head.blocked
            return
        # The completed turn is committed, so the next turn continues from it.
        assert "continue from this response" in failed["response"]["error"]["message"]
        assert not head.blocked and head.owner is None
        assert head.binding is not None and head.binding.response_id == context.response_id
        following = ResponseContext(response_id=IdGenerator.new_id("resp"), mode_flags=MagicMock())
        events = await _collect_workflow_events(
            server,
            CreateResponse(input="ignored", store=True, previous_response_id=context.response_id),
            following,
            asyncio.Event(),
        )
        completed = next(
            event["response"]
            for event in events
            if isinstance(event, Mapping) and event.get("type") == "response.completed"
        )
        assert completed["output"][0]["output"] == {"text": "turn", "count": 2}
    finally:
        reset_request_context(token)


async def test_native_workflow_rejects_unstored_background_recovery(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTSERVER_STATE_ROOT", str(tmp_path))
    server = _server(
        parser=_parse_count,
        response_store=FileResponseStore(storage_dir=tmp_path / "responses"),
        background_recovery=True,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        response = await client.post(
            "/responses", json={"input": "1", "agent_session_id": "sandbox", "store": False, "background": True}
        )
    assert response.status_code == 400

    request = CreateResponse(input="1", store=False, background=True)
    context = ResponseContext(response_id=IdGenerator.new_id("resp"), mode_flags=MagicMock())
    context.is_recovery = True
    token = set_request_context(FoundryAgentRequestContext(session_id="sandbox", user_id="user", call_id="call"))
    try:
        events = await _collect_workflow_events(server, request, context, asyncio.Event())
    finally:
        reset_request_context(token)
    failed = next(event for event in events if isinstance(event, Mapping) and event["type"] == "response.failed")
    assert "stored background response" in failed["response"]["error"]["message"]


async def test_registry_backed_executor_gets_native_options_and_resource_lifecycle() -> None:
    calls: list[dict[str, Any]] = []
    lifecycle: list[str] = []

    def create(request: ResponsesRequest) -> Workflow:
        agent = Agent(
            client=_RecordingClient(calls, lifecycle),
            name="registered",
            default_options=cast(ChatOptions[Any], {"temperature": 0.2, "store": True}),
        )
        return _build(_RegistryExecutor(agent))

    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        return WorkflowTurn(
            input=request.get_input_text(),
            client_kwargs={"options": {"temperature": request.options["temperature"]}},
        )

    response = await _post(_server(create, parser=parse), "hello", temperature=0.7)

    assert response["status"] == "completed", response
    assert _texts(response) == ["safe"]
    assert calls[0]["options"]["temperature"] == 0.7
    assert calls[0]["options"]["store"] is False
    assert lifecycle == ["open", "close"]


@pytest.mark.parametrize("failure", ["parser", "continuation"])
async def test_request_owned_resources_stay_closed_when_pre_execution_preparation_fails(failure: str) -> None:
    calls: list[dict[str, Any]] = []
    lifecycle: list[str] = []

    def create(request: ResponsesRequest) -> Workflow:
        agent = Agent(client=_RecordingClient(calls, lifecycle), name="owned")
        return _build(AgentExecutor(agent, id="owned"))

    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        raise ValueError("malformed typed input")

    kwargs = {"previous_response_id": IdGenerator.new_response_id()} if failure == "continuation" else {}
    response = await _post(_server(create, parser=parse), "hello", **kwargs)

    assert response["status"] == "failed"
    assert calls == []
    # The host enters factory agents only after validation, so a rejected turn opens nothing.
    assert lifecycle == []


async def test_native_provider_that_ignores_store_false_cannot_commit_or_leak_token() -> None:
    calls: list[dict[str, Any]] = []
    lifecycle: list[str] = []

    def create(request: ResponsesRequest) -> Workflow:
        agent = Agent(client=_RecordingClient(calls, lifecycle, violates_store=True), name="model")
        return _build(AgentExecutor(agent, id="model"))

    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        return WorkflowTurn(input=[Message("user", "test")])

    response = await _post(_server(create, parser=parse), "one", store=False)
    assert response["status"] == "failed"
    assert not response["output"]
    assert "private-service-id" not in json.dumps(response)
    assert lifecycle == ["open", "close"]
    assert len(calls) == 1 and calls[0]["options"]["store"] is False


async def test_bare_raw_agent_fails_before_dispatch_instead_of_pretending_to_apply_options() -> None:
    calls: list[dict[str, Any]] = []

    def create(request: ResponsesRequest) -> Workflow:
        return _build(AgentExecutor(RawAgent(client=_RecordingClient(calls, []), name="raw"), id="raw"))

    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        return WorkflowTurn(input=[Message("user", "test")])

    response = await _post(_server(create, parser=parse), "one", temperature=0.4)
    assert response["status"] == "failed"
    assert calls == []


@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("stream", [False, True])
async def test_raw_agent_fresh_factory_matches_explicit_defaults(stored: bool, stream: bool) -> None:
    calls: list[dict[str, Any]] = []
    lifecycle: list[str] = []

    def create(request: ResponsesRequest) -> Workflow:
        agent = RawAgent(
            client=_RecordingClient(calls, lifecycle),
            name="raw",
            default_options=cast(
                ChatOptions[Any],
                {
                    "temperature": request.options["temperature"],
                    "max_tokens": request.options["max_tokens"],
                    "store": False,
                },
            ),
        )
        return _build(AgentExecutor(agent, id="raw"))

    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        return WorkflowTurn(input=[Message("user", request.get_input_text() or "")])

    server = _server(create, parser=parse)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        response = await client.post(
            "/responses",
            json={
                "input": "hello",
                "agent_session_id": "sandbox",
                "store": stored,
                "stream": stream,
                "temperature": 0.6,
                "max_output_tokens": 9,
            },
        )
    assert response.status_code == 200
    if stream:
        payloads = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        final = next(item["response"] for item in payloads if item["type"] == "response.completed")
    else:
        final = response.json()
    assert final["status"] == "completed", final
    assert _texts(final) == ["safe"]
    assert calls[0]["options"]["temperature"] == 0.6
    assert calls[0]["options"]["max_tokens"] == 9
    assert calls[0]["options"]["store"] is False
    assert "options" not in calls[0]["kwargs"]
    assert lifecycle == ["open", "close"]


@pytest.mark.parametrize("default_store", [None, True])
async def test_raw_agent_unverified_storage_defaults_fail_before_claim(default_store: bool | None) -> None:
    calls: list[dict[str, Any]] = []
    lifecycle: list[str] = []

    def create(request: ResponsesRequest) -> Workflow:
        options: ChatOptions[Any] = {}
        if default_store is not None:
            options["store"] = default_store
        return _build(
            AgentExecutor(
                RawAgent(
                    client=_RecordingClient(calls, lifecycle),
                    name="raw",
                    default_options=options,
                ),
                id="raw",
            )
        )

    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        return WorkflowTurn(input=[Message("user", "hello")])

    response = await _post(_server(create, parser=parse), "hello")
    assert response["status"] == "failed"
    assert calls == [] and lifecycle == []


@pytest.mark.parametrize("stored", [False, True])
async def test_raw_agent_private_continuation_violation_never_publishes_output(stored: bool) -> None:
    calls: list[dict[str, Any]] = []
    lifecycle: list[str] = []

    def create(request: ResponsesRequest) -> Workflow:
        return _build(
            AgentExecutor(
                RawAgent(
                    client=_RecordingClient(calls, lifecycle, violates_store=True),
                    name="raw",
                    default_options=cast(ChatOptions[Any], {"store": False}),
                ),
                id="raw",
            )
        )

    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        return WorkflowTurn(input=[Message("user", "hello")])

    response = await _post(_server(create, parser=parse), "hello", store=stored)
    assert response["status"] == "failed"
    assert not response["output"]
    assert "private-service-id" not in json.dumps(response)
    assert calls[0]["options"]["store"] is False
    assert lifecycle == ["open", "close"]


async def test_real_sdk_background_polling_pairs_each_step_and_usage() -> None:
    started, release, stopped = (asyncio.Event() for _ in range(3))
    server = _server(_progress_factory(started, release, stopped), parser=_parse_count)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        pending = await client.post(
            "/responses",
            json={
                "input": "2",
                "agent_session_id": "sandbox",
                "store": True,
                "background": True,
            },
        )
        assert pending.status_code == 200
        response_id = pending.json()["id"]
        await asyncio.wait_for(started.wait(), timeout=2)
        release.set()
        result = await _poll(client, response_id)
    assert result["status"] == "completed", result
    assert _texts(result) == ["2", "1", "0"]
    assert result["usage"]["total_tokens"] == 6
    assert stopped.is_set()


async def test_real_sdk_background_cancel_drains_suspended_executor_and_blocks_claim() -> None:
    started, release, stopped = (asyncio.Event() for _ in range(3))
    server = _server(_progress_factory(started, release, stopped), parser=_parse_count)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        pending = await client.post(
            "/responses",
            json={
                "input": "2",
                "agent_session_id": "sandbox",
                "store": True,
                "background": True,
            },
        )
        response_id = pending.json()["id"]
        await asyncio.wait_for(started.wait(), timeout=2)
        cancelled = await client.post(f"/responses/{response_id}/cancel")
        assert cancelled.status_code == 200, cancelled.text
        await asyncio.wait_for(stopped.wait(), timeout=2)
        result = await _poll(client, response_id)
    assert result["status"] == "cancelled"
    binding_store = FoundryWorkflowBindingStore(FoundryRequestScope("sandbox", None, None, False))
    # Executor shutdown can precede asynchronous persistence of the blocked binding.
    for _ in range(150):
        record, _ = await binding_store.get_response(response_id)
        if record is not None and record.status == "blocked":
            break
        await asyncio.sleep(0.01)
    assert record is not None and record.status == "blocked"


async def test_real_sdk_raw_agent_cancel_closes_request_owned_client_in_trusted_context() -> None:
    from azure.ai.agentserver.core import get_request_context

    started, release, stopped = (asyncio.Event() for _ in range(3))
    lifecycle: list[str] = []
    cleanup_calls: list[str | None] = []

    class GatedClient(_RecordingClient):
        def _inner_get_response(self, **kwargs: Any) -> Any:
            async def updates() -> AsyncIterator[ChatResponseUpdate]:
                started.set()
                try:
                    await release.wait()
                    yield ChatResponseUpdate(role="assistant", contents=[Content.from_text("too late")])
                finally:
                    stopped.set()

            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

        async def __aexit__(self, *args: object) -> None:
            cleanup_calls.append(get_request_context().call_id)
            await super().__aexit__(*args)

    def create(request: ResponsesRequest) -> Workflow:
        agent = RawAgent(
            client=GatedClient([], lifecycle),
            name="raw",
            default_options=cast(ChatOptions[Any], {"store": False}),
        )
        return _build(AgentExecutor(agent, id="raw"))

    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        return WorkflowTurn(input=[Message("user", "wait")])

    server = _server(create, parser=parse)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
        pending = await client.post(
            "/responses",
            headers={"x-agent-foundry-call-id": "trusted-original-call"},
            json={"input": "wait", "agent_session_id": "sandbox", "store": True, "background": True},
        )
        response_id = pending.json()["id"]
        await asyncio.wait_for(started.wait(), timeout=2)
        cancelled = await client.post(
            f"/responses/{response_id}/cancel",
            headers={"x-agent-foundry-call-id": "cancel-request-call"},
        )
        assert cancelled.status_code == 200
        await asyncio.wait_for(stopped.wait(), timeout=2)
        result = await _poll(client, response_id)
    assert result["status"] == "cancelled"
    assert lifecycle == ["open", "close"]
    assert cleanup_calls == ["trusted-original-call"]
    assert "too late" not in json.dumps(result)


async def test_real_sdk_foreground_disconnect_closes_native_raw_agent_and_blocks_resume() -> None:
    started, release, stopped = (asyncio.Event() for _ in range(3))
    lifecycle: list[str] = []

    class GatedClient(_RecordingClient):
        def _inner_get_response(self, **kwargs: Any) -> Any:
            async def updates() -> AsyncIterator[ChatResponseUpdate]:
                started.set()
                try:
                    await release.wait()
                    yield ChatResponseUpdate(role="assistant", contents=[Content.from_text("too late")])
                finally:
                    stopped.set()

            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

    def create(request: ResponsesRequest) -> Workflow:
        return _build(
            AgentExecutor(
                RawAgent(
                    client=GatedClient([], lifecycle),
                    name="raw",
                    default_options=cast(ChatOptions[Any], {"store": False}),
                ),
                id="raw",
            )
        )

    async def parse(request: ResponsesRequest) -> WorkflowTurn[Any]:
        return WorkflowTurn(input=[Message("user", "wait")])

    server = _server(create, parser=parse)
    body = json.dumps({"input": "wait", "agent_session_id": "sandbox", "store": True, "stream": True}).encode()
    delivered = False
    messages: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        messages.append(dict(message))

    scope: Any = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/responses",
        "raw_path": b"/responses",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    }
    await asyncio.wait_for(server(scope, receive, send), timeout=3)
    await asyncio.wait_for(stopped.wait(), timeout=2)
    assert lifecycle == ["open", "close"]
    wire = b"".join(message.get("body", b"") for message in messages)
    assert b"response.completed" not in wire and b"too late" not in wire


@pytest.mark.parametrize("outer_checkpoint_failure", [False, True])
async def test_real_sdk_shutdown_and_restart_recovers_exact_background_output(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    outer_checkpoint_failure: bool,
) -> None:
    monkeypatch.setenv("AGENTSERVER_SHUTDOWN_GRACE_SECONDS", "0.1")
    started, release, stopped = (asyncio.Event() for _ in range(3))

    class FailingCheckpointStore(FileResponseStore):
        fail_intermediate = outer_checkpoint_failure
        failures = 0

        async def update_response(self, response: Any, **kwargs: Any) -> None:
            if self.fail_intermediate and response.get("status") == "in_progress" and response.get("output"):
                self.failures += 1
                raise RuntimeError("Synthetic intermediate SDK checkpoint failure.")
            await super().update_response(response, **kwargs)

    provider = FailingCheckpointStore(storage_dir=tmp_path / "responses")
    factory = _progress_factory(started, release, stopped)
    server = _server(
        factory,
        parser=_parse_count,
        response_store=provider,
        background_recovery=True,
        shutdown_grace_period_seconds=1,
    )
    paired = asyncio.Event()
    original = HostedWorkflowRun.stage

    async def stage(run: HostedWorkflowRun, snapshot: Any, **kwargs: Any) -> None:
        await original(run, snapshot, **kwargs)
        if snapshot.get("output"):
            paired.set()

    try:
        with patch.object(HostedWorkflowRun, "stage", stage):
            async with (
                server.router.lifespan_context(server),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client,
            ):
                pending = await client.post(
                    "/responses",
                    json={
                        "input": "2",
                        "agent_session_id": "sandbox",
                        "store": True,
                        "background": True,
                    },
                )
                assert pending.status_code == 200
                response_id = pending.json()["id"]
                await asyncio.wait_for(started.wait(), timeout=3)
                await asyncio.wait_for(paired.wait(), timeout=3)
        assert stopped.is_set()
        if outer_checkpoint_failure:
            assert provider.failures > 0
        provider.fail_intermediate = False
        release.set()
        restarted = _server(
            factory,
            parser=_parse_count,
            response_store=provider,
            background_recovery=True,
            shutdown_grace_period_seconds=1,
        )
        async with (
            restarted.router.lifespan_context(restarted),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted), base_url="http://test") as client,
        ):
            result = await _poll(client, response_id)
        assert result["status"] == "completed", result
        assert _texts(result) == ["2", "1", "0"]
        assert result["usage"]["total_tokens"] == 6
    finally:
        release.set()
