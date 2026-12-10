# Copyright (c) Microsoft. All rights reserved.

"""Helpers for tests of behavior that all four Foundry hosts share."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, TypeVar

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
    Message,
    ResponseStream,
    ServiceSessionId,
    Workflow,
    WorkflowBuilder,
    WorkflowContext,
    handler,
    response_handler,
)

from agent_framework_foundry_hosting import AgentSessionStoreProvider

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


def build_minimal_workflow() -> Workflow:
    """Build a fresh one-executor workflow with a stable name and executor ID."""
    return WorkflowBuilder(name="minimal", start_executor=_EchoExecutor()).build()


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
