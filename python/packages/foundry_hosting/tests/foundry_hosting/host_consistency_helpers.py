# Copyright (c) Microsoft. All rights reserved.

"""Helpers for tests of behavior that all four Foundry hosts share."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any, TypeVar

from agent_framework import (
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    Content,
    Executor,
    Message,
    ServiceSessionId,
    Workflow,
    WorkflowBuilder,
    WorkflowContext,
    handler,
)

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
