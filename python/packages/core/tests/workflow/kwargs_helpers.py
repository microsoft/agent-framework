# Copyright (c) Microsoft. All rights reserved.

"""Reusable fakes for workflow invocation-kwargs tests."""

from collections.abc import AsyncIterable, Awaitable, Mapping, Sequence
from typing import Any, Literal, overload

from agent_framework import (
    AgentResponse,
    AgentResponseUpdate,
    AgentRunInputs,
    AgentSession,
    BaseAgent,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Executor,
    Message,
    ResponseStream,
    WorkflowContext,
    handler,
)
from agent_framework._clients import BaseChatClient
from agent_framework._tools import FunctionInvocationLayer


class KwargsCapturingAgent(BaseAgent):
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


class ApprovalKwargsAgent(KwargsCapturingAgent):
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


class FanOutExecutor(Executor):
    """Executor that forwards its string input to every connected executor."""

    @handler
    async def fan_out(self, message: str, ctx: WorkflowContext[str]) -> None:
        await ctx.send_message(message)


class ScriptedApprovalClient(FunctionInvocationLayer[Any], BaseChatClient[Any]):
    """Chat client that requests the approval-gated ``write`` tool once, then replies with text."""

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
