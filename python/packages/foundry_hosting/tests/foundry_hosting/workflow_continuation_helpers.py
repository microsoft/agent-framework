# Copyright (c) Microsoft. All rights reserved.

"""Shared Foundry host fixtures for workflow continuation, request handling, and tool approvals."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timezone
from importlib import import_module
from typing import Any, TypeVar, cast
from unittest.mock import MagicMock

import httpx
from agent_framework import (
    Agent,
    AgentExecutor,
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    BaseChatClient,
    ChatMiddlewareLayer,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Executor,
    FunctionInvocationLayer,
    FunctionTool,
    Message,
    RawAgent,
    ResponseStream,
    ServiceSessionId,
    Workflow,
    WorkflowBuilder,
    WorkflowContext,
    WorkflowEvent,
    handler,
    response_handler,
    tool,
)
from agent_framework.exceptions import ToolExecutionException, UserInputRequiredException
from agent_framework_foundry import FoundryChatClient
from agent_framework_foundry_hosting_invocations import (
    InvocationsWorkflowHostServer,
)
from agent_framework_foundry_hosting_invocations._invocations_shared import _workflow_frame
from agent_framework_foundry_hosting_responses import (
    ResponsesRequest,
)
from azure.ai.agentserver.responses import InMemoryResponseProvider
from mcp import MCPError
from openai import AsyncOpenAI, DefaultAsyncHttpxClient
from starlette.requests import ClientDisconnect, Request

from agent_framework_foundry_hosting import (
    AgentSessionStoreProvider,
    WorkflowTurn,
)
from agent_framework_foundry_hosting._consent import CONSENT_ERROR_CODE


class _ReviewBeforeModel(Executor):
    def __init__(self) -> None:
        super().__init__("review")

    @handler
    async def start(self, message: str, ctx: WorkflowContext[str]) -> None:
        await ctx.request_info(message, str, request_id="first")
        await ctx.request_info(message, str, request_id="second")

    @response_handler
    async def decide(self, request: str, response: str, ctx: WorkflowContext[str]) -> None:
        replies = [*ctx.get_state("replies", []), response]
        ctx.set_state("replies", replies)
        if len(replies) == 2:
            await ctx.send_message(" ".join(replies))


def continuation_workflow(calls: list[dict[str, Any]], *, bare_raw: bool = False) -> Workflow:
    sdk_httpx = import_module(DefaultAsyncHttpxClient.__mro__[1].__module__.partition(".")[0])

    def respond(request: Any) -> Any:
        payload = json.loads(request.content)
        calls.append(payload)
        assert payload["stream"] is True
        assert payload["store"] is False
        assert not payload.get("background", False)
        output = {
            "type": "message",
            "id": "msg_foreground",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "APPROVED", "annotations": [], "logprobs": []}],
        }
        response = {
            "id": "resp_private_foreground",
            "object": "response",
            "created_at": 1_700_000_000,
            "model": "test-model",
            "status": "in_progress",
            "output": [],
            "store": False,
            "background": False,
        }
        events: list[dict[str, Any]] = [
            {"type": "response.created", "response": response},
            {"type": "response.in_progress", "response": response},
            {"type": "response.output_item.added", "output_index": 0, "item": {**output, "content": []}},
            {
                "type": "response.output_text.delta",
                "item_id": output["id"],
                "output_index": 0,
                "content_index": 0,
                "delta": "APPROVED",
                "logprobs": [],
            },
            {"type": "response.output_item.done", "output_index": 0, "item": output},
            {"type": "response.completed", "response": {**response, "status": "completed", "output": [output]}},
        ]
        body = "".join(
            f"event: {event['type']}\ndata: {json.dumps({**event, 'sequence_number': index})}\n\n"
            for index, event in enumerate(events)
        )
        return sdk_httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body + "data: [DONE]\n\n")

    api_client = AsyncOpenAI(
        api_key="test-key",
        base_url="https://provider.test/v1",
        max_retries=0,
        http_client=DefaultAsyncHttpxClient(transport=sdk_httpx.MockTransport(respond)),
    )
    project = MagicMock()
    project.get_openai_client.return_value = api_client
    agent_type = RawAgent if bare_raw else Agent
    model = AgentExecutor(
        agent_type(
            client=FoundryChatClient(project_client=project, model="test-model"),
            default_options=cast(Any, {"store": False}),
        ),
        id="model",
    )
    review = _ReviewBeforeModel()
    return WorkflowBuilder(name="foreground-hitl", start_executor=review).add_edge(review, model).build()


BuiltT = TypeVar("BuiltT")

ACCEPTED_FACTORY_FORMS = (
    "named",
    "keyword_only",
    "optional_named",
    "other_name",
    "positional_only",
    "variadic",
    "named_after_optional",
    "named_beside_optional",
)

REJECTED_FACTORIES: dict[str, Callable[..., Any]] = {
    "zero_argument": lambda: None,
    "optional_configuration": lambda model="gpt-4": None,
    "variadic_keyword": lambda **request: None,
    "second_required_positional": lambda request, dependency: None,
    "second_required_keyword": lambda request, *, dependency: None,
    "required_dependency_before_optional_request": lambda dependency, request=None: None,
}


def make_factory(form: str, build: Callable[[], BuiltT], received: list[object]) -> Callable[..., BuiltT]:
    """Return a factory in one accepted call form that records the value it received as the request."""

    def record(value: object) -> BuiltT:
        received.append(value)
        return build()

    def named(request: object) -> BuiltT:
        return record(request)

    def keyword_only(*, request: object) -> BuiltT:
        return record(request)

    def optional_named(request: object = None) -> BuiltT:
        return record(request)

    def other_name(context: object) -> BuiltT:
        return record(context)

    def positional_only(request: object, /) -> BuiltT:
        return record(request)

    def variadic(*values: object) -> BuiltT:
        return record(values[0])

    def named_after_optional(model: str = "model", *, request: object) -> BuiltT:
        assert model == "model"
        return record(request)

    def named_beside_optional(first: object = None, request: object = None) -> BuiltT:
        assert first is None
        return record(request)

    factories: dict[str, Callable[..., BuiltT]] = {
        "named": named,
        "keyword_only": keyword_only,
        "optional_named": optional_named,
        "other_name": other_name,
        "positional_only": positional_only,
        "variadic": variadic,
        "named_after_optional": named_after_optional,
        "named_beside_optional": named_beside_optional,
    }
    return factories[form]


class MinimalAgent:
    """Smallest object that satisfies ``SupportsAgentRun``; it answers every run with fixed text."""

    def __init__(self, text: str = "ok") -> None:
        self.id = "minimal-agent"
        self.name: str | None = "Minimal Agent"
        self.description: str | None = "An agent for host tests"
        self._text = text

    def run(self, messages: Any = None, *, stream: bool = False, session: AgentSession | None = None, **_: Any) -> Any:
        if stream:

            async def updates() -> AsyncIterator[AgentResponseUpdate]:
                yield AgentResponseUpdate(contents=[Content.from_text(self._text)], role="assistant")

            return updates()

        async def response() -> AgentResponse:
            return AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text(self._text)])])

        return response()

    def create_session(self, *, session_id: str | None = None) -> AgentSession:
        return AgentSession(session_id=session_id)

    def get_session(self, service_session_id: str | ServiceSessionId, *, session_id: str | None = None) -> AgentSession:
        return AgentSession(service_session_id=service_session_id, session_id=session_id)


class _EchoExecutor(Executor):
    def __init__(self) -> None:
        super().__init__("echo")

    @handler
    async def run(self, message: str, ctx: WorkflowContext[str, str]) -> None:
        await ctx.yield_output(message)


class _PromptExecutor(Executor):
    def __init__(self) -> None:
        super().__init__("prompt")

    @handler
    async def forward(self, message: str, ctx: WorkflowContext[str]) -> None:
        await ctx.send_message(message)


def build_minimal_workflow() -> Workflow:
    """Build a fresh one-executor workflow with a stable name and executor ID."""
    return WorkflowBuilder(name="minimal", start_executor=_EchoExecutor()).build()


def workflow_with_agent(agent: Agent[Any]) -> Workflow:
    """Build a one-prompt workflow that runs the supplied agent."""
    prompt = _PromptExecutor()
    return WorkflowBuilder(start_executor=prompt).add_edge(prompt, AgentExecutor(agent)).build()


class ContextChatClient(
    FunctionInvocationLayer[ChatOptions], ChatMiddlewareLayer[ChatOptions], BaseChatClient[ChatOptions]
):
    """Chat client that records its entry and exit, can fail its entry, and answers with fixed text."""

    STORES_BY_DEFAULT = False

    def __init__(self, events: list[str], *, fail_enter: bool = False, text: str = "done") -> None:
        super().__init__(middleware=[])
        self.events = events
        self.fail_enter = fail_enter
        self.text = text

    async def __aenter__(self) -> ContextChatClient:
        self.events.append("enter")
        if self.fail_enter:
            raise RuntimeError("client open failed")
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.events.append("exit")

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        self.events.append("run")
        contents = [Content.from_text(self.text)]

        async def updates() -> AsyncIterator[ChatResponseUpdate]:
            yield ChatResponseUpdate(role="assistant", contents=contents)

        async def complete() -> ChatResponse:
            return ChatResponse(messages=[Message("assistant", contents=contents)])

        return ResponseStream(updates(), finalizer=ChatResponse.from_updates) if stream else complete()


class ScriptedToolClient(
    FunctionInvocationLayer[ChatOptions], ChatMiddlewareLayer[ChatOptions], BaseChatClient[ChatOptions]
):
    """Chat client that answers each model call with the next scripted contents; the last entry repeats."""

    STORES_BY_DEFAULT = False

    def __init__(self, script: Sequence[Sequence[Content]]) -> None:
        super().__init__(middleware=[])
        self.script = [list(contents) for contents in script]
        self.calls: list[list[Message]] = []

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        self.calls.append(list(messages))
        scripted = self.script[min(len(self.calls), len(self.script)) - 1]
        # A model issues new content objects for each call.
        contents = [Content.from_dict(content.to_dict()) for content in scripted]

        async def updates() -> AsyncIterator[ChatResponseUpdate]:
            for content in contents:
                yield ChatResponseUpdate(role="assistant", contents=[content], message_id=f"message-{len(self.calls)}")

        async def complete() -> ChatResponse:
            return ChatResponse(messages=[Message("assistant", contents=contents)])

        return ResponseStream(updates(), finalizer=ChatResponse.from_updates) if stream else complete()


def tool_call(name: str, call_id: str, **arguments: Any) -> Content:
    """Build one scripted model call of a tool."""
    return Content.from_function_call(call_id=call_id, name=name, arguments=json.dumps(arguments))


def approval_agent(
    script: Sequence[Sequence[Content]], executed: list[str], *, tool_names: Sequence[str] = ("delete_file",)
) -> Agent:
    """Build an agent whose tools need approval and record each execution as ``name:path``."""

    def build(name: str) -> FunctionTool:
        def run(path: str) -> str:
            executed.append(f"{name}:{path}")
            return f"{name} finished"

        return tool(run, name=name, description=name, approval_mode="always_require")

    return Agent(client=ScriptedToolClient(script), name="agent", tools=[build(name) for name in tool_names])


CONSENT_LINK = "https://test.consent.azure-apihub.net/authorize"


def consent_error(link: str = CONSENT_LINK, *, name: str = "learn") -> Exception:
    """Build the error with which the Foundry MCP gateway reports that a tool source needs OAuth consent."""
    error = {"name": name, "type": "mcp", "error": {"code": "CONSENT_REQUIRED", "message": link}}
    payload = json.dumps({"errors": [error]})
    inner = MCPError(CONSENT_ERROR_CODE, f"tools/list failed for 1 tool source(s) {payload}")
    return ToolExecutionException("MCP consent required", inner_exception=inner)


def consent_tool(link: str = CONSENT_LINK) -> FunctionTool:
    """Build a tool that asks for OAuth consent when it runs, as a Foundry toolbox tool does."""

    def connect() -> str:
        request = Content.from_oauth_consent_request(link, additional_properties={"openai": {"server_label": "learn"}})
        raise UserInputRequiredException(contents=[request])

    return tool(connect, name="connect", description="connect")


class InvocationReply:
    """One Invocations agent answer in one shape for JSON and SSE: the text, the request frames, the error."""

    def __init__(self, response: httpx.Response) -> None:
        self.status_code = response.status_code
        self.raw = response.text
        self.events: list[tuple[str, dict[str, Any]]] = []
        if response.headers["content-type"].startswith("text/event-stream"):
            for frame in response.text.split("\n\n"):
                if frame.startswith("event: "):
                    event, data = frame.split("\n", 1)
                    self.events.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
            self.text = "".join(data["text"] for event, data in self.events if event == "delta")
            self.requests = [data for event, data in self.events if event == "request_info"]
            self.error = next((data for event, data in self.events if event == "error"), None)
            self.done = any(event == "done" for event, _ in self.events)
        else:
            body = response.json()
            self.text = body.get("response", "")
            self.requests = body.get("requests", [])
            self.error = body.get("error")
            self.done = response.status_code == 200
            self.body = body


async def invoke_agent(host: Any, text: str = "go", *, stream: bool = False, **kwargs: Any) -> InvocationReply:
    """Send one turn to an Invocations agent host and read its answer."""
    return InvocationReply(await post_turn(host, text, stream=stream, **kwargs))


async def reply_to_requests(
    host: Any, decisions: Mapping[str, bool], *, stream: bool = False, **kwargs: Any
) -> InvocationReply:
    """Answer pending approval requests with the default body."""
    body = {"responses": {request_id: {"approved": approved} for request_id, approved in decisions.items()}}
    return InvocationReply(await post_turn(host, body={**body, "stream": stream}, **kwargs))


FAILING_TEXT = "fail"


class GatedChatClient(ContextChatClient):
    """Chat client that records the last user text of each call and holds the call for ``held_text`` at a gate.

    A call for ``FAILING_TEXT`` raises.
    """

    def __init__(self, runs: list[str], started: asyncio.Event, gate: asyncio.Event, *, held_text: str) -> None:
        super().__init__([])
        self.runs = runs
        self.started = started
        self.gate = gate
        self.held_text = held_text

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        text = messages[-1].text
        contents = [Content.from_text(f"answer to {text}")]

        async def hold() -> None:
            self.runs.append(text)
            if text == FAILING_TEXT:
                raise RuntimeError("turn failed")
            if text == self.held_text:
                self.started.set()
                await self.gate.wait()

        async def updates() -> AsyncIterator[ChatResponseUpdate]:
            await hold()
            yield ChatResponseUpdate(role="assistant", contents=contents)

        async def complete() -> ChatResponse:
            await hold()
            return ChatResponse(messages=[Message("assistant", contents=contents)])

        return ResponseStream(updates(), finalizer=ChatResponse.from_updates) if stream else complete()


class GatedExecutor(Executor):
    """Record each message and hold the turn for ``held_text`` at a gate. A turn for ``FAILING_TEXT`` raises."""

    def __init__(self, runs: list[str], started: asyncio.Event, gate: asyncio.Event, *, held_text: str) -> None:
        super().__init__("gated")
        self.runs = runs
        self.started = started
        self.gate = gate
        self.held_text = held_text

    @handler
    async def run(self, message: str, ctx: WorkflowContext[None, str]) -> None:
        self.runs.append(message)
        if message == FAILING_TEXT:
            raise RuntimeError("turn failed")
        if message == self.held_text:
            self.started.set()
            await self.gate.wait()
        await ctx.yield_output(f"answer to {message}")


def gated_host(
    host_type: type[Any], gate: asyncio.Event, *, held_text: str = "first", **settings: Any
) -> tuple[Any, asyncio.Event, list[str]]:
    """Build a host whose turn for ``held_text`` waits at ``gate``.

    Returns the host, an event that is set when the held turn runs, and the texts of the turns that ran.
    """
    runs: list[str] = []
    started = asyncio.Event()
    if is_workflow_host(host_type):

        def create(request: Any) -> Workflow:
            executor = GatedExecutor(runs, started, gate, held_text=held_text)
            return WorkflowBuilder(name="gated", start_executor=executor).build()

        return build_host(host_type, source=create, **settings), started, runs
    agent = Agent(client=GatedChatClient(runs, started, gate, held_text=held_text), name="agent")
    return build_host(host_type, source=agent, **settings), started, runs


def build_agent_workflow(events: list[str], *, fail_enter: bool = False, name: str = "agent-entry") -> Workflow:
    """Build a fresh workflow whose only executor runs an agent with a context-managed client."""
    agent = Agent(client=ContextChatClient(events, fail_enter=fail_enter), name="agent")
    return WorkflowBuilder(name=name, start_executor=AgentExecutor(agent, id="agent")).build()


@dataclass(frozen=True)
class UnlistedReply:
    """Application reply type that no test puts on a checkpoint allowlist."""

    value: str


class AnyReplyExecutor(Executor):
    """Ask for two replies of any type and record each reply that a response handler receives."""

    def __init__(self, replies: list[object]) -> None:
        super().__init__("any-reply")
        self.replies = replies

    @handler
    async def start(self, message: str, ctx: WorkflowContext[None, str]) -> None:
        await ctx.request_info(f"{message}:first", response_type=object, request_id="first")
        await ctx.request_info(f"{message}:second", response_type=object, request_id="second")

    @response_handler
    async def decide(self, request: str, response: object, ctx: WorkflowContext[None, str]) -> None:
        self.replies.append(response)
        await ctx.yield_output(f"{request}:answered")


class ScriptedOutputExecutor(Executor):
    """Yield fixed outputs for each message; optionally ask for one reply before the output at ``pause_before``."""

    def __init__(self, outputs: Sequence[Any], *, pause_before: int | None = None) -> None:
        super().__init__("scripted")
        self.outputs = list(outputs)
        self.pause_before = pause_before

    @handler
    async def start(self, message: str, ctx: WorkflowContext[None, Any]) -> None:
        for index, output in enumerate(self.outputs):
            if index == self.pause_before:
                await ctx.request_info("confirm", response_type=bool, request_id="confirm")
            await ctx.yield_output(output)
        if self.pause_before == len(self.outputs):
            await ctx.request_info("confirm", response_type=bool, request_id="confirm")

    @response_handler
    async def decide(self, request: str, response: bool, ctx: WorkflowContext[None, Any]) -> None:
        await ctx.yield_output(f"confirmed:{response}")


def scripted_invocations_host(
    outputs: Sequence[Any], *, max_stored_output_bytes: int, pause_before: int | None = None
) -> InvocationsWorkflowHostServer:
    """Host a workflow that yields ``outputs`` for each turn, with the given limit on stored output."""
    return InvocationsWorkflowHostServer(
        workflow=lambda request: WorkflowBuilder(
            name="scripted", start_executor=ScriptedOutputExecutor(outputs, pause_before=pause_before)
        ).build(),
        parse_input=parse_invocations_text_turn,
        max_stored_output_bytes=max_stored_output_bytes,
        agent_server_kwargs={"configure_observability": None},
    )


def output_frame(data: Any, *, executor_id: str = "agent") -> dict[str, Any]:
    """Build the Invocations wire frame of one workflow output."""
    frame = _workflow_frame(WorkflowEvent("output", data=data, executor_id=executor_id))
    assert frame is not None
    return frame


def text_update(text: str, *, message_id: str = "message-1", **fields: Any) -> AgentResponseUpdate:
    """Build one streamed text update of an assistant message."""
    return AgentResponseUpdate(
        contents=[Content.from_text(text)], role="assistant", message_id=message_id, response_id="response-1", **fields
    )


STAMP = datetime(2026, 12, 10, 9, 30, tzinfo=timezone.utc)


@dataclass(frozen=True)
class StampedOutput:
    """Workflow output that carries a date and a datetime."""

    at: datetime
    day: date


class StampedExecutor(Executor):
    """Yield one output with date values for each message."""

    def __init__(self) -> None:
        super().__init__("stamped")

    @handler
    async def run(self, message: str, ctx: WorkflowContext[None, StampedOutput]) -> None:
        await ctx.yield_output(StampedOutput(at=STAMP, day=STAMP.date()))


class SubclassedSessionStoreProvider(AgentSessionStoreProvider):
    """Subclass of the default session store provider that changes no behavior."""


def is_responses_host(host_type: type[Any]) -> bool:
    return host_type.__name__.startswith("Responses")


def is_workflow_host(host_type: type[Any]) -> bool:
    return "Workflow" in host_type.__name__


async def parse_invocations_text_turn(request: Request) -> WorkflowTurn[str]:
    """Read ``{"text": ..., "stream": ...}`` or ``{"responses": {...}, "stream": ...}`` as one workflow turn."""
    payload = await request.json()
    if "responses" in payload:
        return WorkflowTurn(responses=payload["responses"], stream=payload.get("stream", False))
    return WorkflowTurn(input=payload["text"], stream=payload.get("stream", False))


def parse_responses_text_turn(request: ResponsesRequest) -> WorkflowTurn[str]:
    """Read the request's input text as one workflow turn."""
    return WorkflowTurn(input=request.get_input_text())


def build_host(host_type: type[Any], *, parse_input: Any = None, source: Any = None, **settings: Any) -> Any:
    """Construct one of the four hosts on local in-memory state.

    ``source`` is the agent, the workflow, or a factory; the default is a minimal agent or workflow factory.
    A workflow host needs a parser; the default reads text for its protocol.
    """
    settings.setdefault("agent_server_kwargs", {"configure_observability": None})
    if is_responses_host(host_type):
        settings.setdefault("response_store", InMemoryResponseProvider())
    if is_workflow_host(host_type):
        default_parser = parse_responses_text_turn if is_responses_host(host_type) else parse_invocations_text_turn
        return host_type(
            source or (lambda request: build_minimal_workflow()),
            parse_input=parse_input or default_parser,
            **settings,
        )
    if parse_input is not None:
        settings["parse_input"] = parse_input
    if source is None:
        # The Responses agent host manages history for the agent, which requires a framework agent.
        source = (
            Agent(client=ContextChatClient([], text="ok"), name="agent")
            if is_responses_host(host_type)
            else MinimalAgent()
        )
    return host_type(source, **settings)


@dataclass(frozen=True)
class HostFailure:
    """A failure as the caller sees it, in one shape for both protocols.

    ``status`` is the ``status`` member of an Invocations error object; a Responses error has none.
    ``text`` is the complete response text, for checks that no private text reached the caller.
    """

    http_status: int
    code: str
    message: str
    status: int | None
    text: str


def invocation_failure(response: httpx.Response) -> HostFailure:
    """Read the error object of a failed Invocations call from the JSON body or the last SSE event."""
    if response.headers["content-type"].startswith("text/event-stream"):
        frames = [frame for frame in response.text.split("\n\n") if frame.startswith("event: ")]
        assert frames, response.text
        event, data = frames[-1].split("\n", 1)
        assert event == "event: error", response.text
        error = json.loads(data.removeprefix("data: "))
    else:
        body = response.json()
        assert set(body) == {"error"}, body
        error = body["error"]
        assert error["status"] == response.status_code, body
    assert set(error) == {"message", "code", "status"}, error
    return HostFailure(response.status_code, error["code"], error["message"], error["status"], response.text)


def response_failure(response: httpx.Response) -> HostFailure:
    """Read the error of a response that a Responses host failed after it created the response."""
    if response.headers["content-type"].startswith("text/event-stream"):
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        body = events[-1]["response"]
    else:
        body = response.json()
    assert body.get("status") == "failed", response.text
    return HostFailure(response.status_code, body["error"]["code"], body["error"]["message"], None, response.text)


async def post_turn(
    host: Any,
    text: str = "hello",
    *,
    stream: bool = False,
    session: str = "session",
    user: str = "user",
    content: bytes | None = None,
    body: Mapping[str, Any] | None = None,
    **fields: Any,
) -> httpx.Response:
    """Send one text turn to a host built by ``build_host`` through its ASGI application.

    ``content`` replaces the JSON body with raw bytes, and ``body`` replaces it with another JSON object.
    ``fields`` are added to the default JSON body.
    """
    responses = is_responses_host(type(host))
    headers = {"x-agent-user-id": user, "x-agent-foundry-call-id": f"call-{text}"}
    if body is not None:
        payload: dict[str, Any] = dict(body)
    elif responses:
        payload = {"input": text, "stream": stream, "agent_session_id": session, **fields}
    elif is_workflow_host(type(host)):
        payload = {"text": text, "stream": stream, **fields}
    else:
        payload = {"messages": text, "stream": stream, **fields}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=host), base_url="http://test") as client:
        path = "/responses" if responses else "/invocations"
        if content is not None:
            return await client.post(
                path,
                params={"agent_session_id": session},
                headers={**headers, "content-type": "application/json"},
                content=content,
            )
        return await client.post(path, params={"agent_session_id": session}, headers=headers, json=payload)


async def post_and_disconnect(
    host: Any, text: str, started: asyncio.Event, *, session: str = "session", user: str = "user", **fields: Any
) -> None:
    """Send one streaming turn through the host's ASGI application, and disconnect once ``started`` is set."""
    responses = is_responses_host(type(host))
    if responses:
        payload: dict[str, Any] = {"input": text, "stream": True, "agent_session_id": session, **fields}
    elif is_workflow_host(type(host)):
        payload = {"text": text, "stream": True, **fields}
    else:
        payload = {"messages": text, "stream": True, **fields}
    body = json.dumps(payload).encode()
    received = False

    async def receive() -> dict[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body}
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        return None

    scope = {
        "type": "http",
        # Before ASGI 2.4 the server reports a disconnect through ``receive``.
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "method": "POST",
        "scheme": "http",
        "path": "/responses" if responses else "/invocations",
        "root_path": "",
        "query_string": f"agent_session_id={session}".encode(),
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-agent-user-id", user.encode()),
            (b"x-agent-foundry-call-id", b"call-disconnect"),
        ],
        "server": ("test", 80),
        "client": ("test", 1234),
    }
    with suppress(ClientDisconnect):
        await host(scope, receive, send)


async def failed_turn(host: Any, text: str = "hello", **kwargs: Any) -> HostFailure:
    """Send one turn that must fail and return the failure that the caller sees."""
    response = await post_turn(host, text, **kwargs)
    return response_failure(response) if is_responses_host(type(host)) else invocation_failure(response)
