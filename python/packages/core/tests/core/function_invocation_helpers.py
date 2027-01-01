# Copyright (c) Microsoft. All rights reserved.

"""Helpers for function-invocation tests."""

import json
from collections import Counter
from collections.abc import AsyncIterable, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from agent_framework import (
    Agent,
    AgentResponse,
    AgentRunInputs,
    AgentSession,
    ChatContext,
    ChatMiddleware,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Message,
    ResponseStream,
    SupportsChatGetResponse,
)

if TYPE_CHECKING:
    from .conftest import MockBaseChatClient

PENDING_SETTLEMENT_STATE_KEY = "_pending_function_settlement"


async def run_chat_response(
    client: SupportsChatGetResponse,
    messages: list[Message],
    *,
    streaming: bool,
    options: ChatOptions,
    session: AgentSession,
    updates: list[ChatResponseUpdate],
) -> ChatResponse:
    """Run one scripted chat response and collect its streaming updates, if any."""
    if not streaming:
        return await client.get_response(messages, options=options, client_kwargs={"session": session})
    stream = client.get_response(messages, stream=True, options=options, client_kwargs={"session": session})
    updates.extend([update async for update in stream])
    return await stream.get_final_response()


class ProviderRejected(Exception):
    """Raised by ``StrictToolPairing`` the way a real provider rejects an invalid tool conversation."""


def pairing_violation(messages: Sequence[Message]) -> str | None:
    """Return why a strict provider rejects the conversation, or ``None`` when it accepts it.

    Tool items must be paired exactly once, and every result must directly follow its call: Chat Completions and
    Anthropic reject user or assistant content between a call and its result. Local approval controls are not
    provider content, but Anthropic sends a message that holds only controls as an empty message, so such a message
    between a call and its result is a violation too. Hosted approvals are provider items and are not checked.
    """
    contents = [content for message in messages for content in message.contents]
    calls = [content.call_id for content in contents if content.type == "function_call"]
    results = [content.call_id for content in contents if content.type == "function_result"]
    duplicated = sorted(
        str(call_id) for counts in (Counter(calls), Counter(results)) for call_id, n in counts.items() if n > 1
    )
    if duplicated:
        return f"Duplicate tool items: {duplicated}"
    if unresolved := [call_id for call_id in calls if call_id not in results]:
        return f"No tool output found for function call {unresolved}"
    if orphaned := [call_id for call_id in results if call_id not in calls]:
        return f"No tool call found for function call output {orphaned}"
    awaiting: set[str | None] = set()
    for message in messages:
        visible = [content for content in message.contents if not content.type.startswith("function_approval_")]
        if not visible:
            local_controls_only = bool(message.contents) and not any(
                getattr(content.function_call, "hosted", False) for content in message.contents
            )
            if awaiting and local_controls_only:
                return (
                    f"Tool calls {sorted(map(str, awaiting))} must be followed by their results, "
                    f"found a {message.role} message with only approval controls, an empty message to Anthropic"
                )
            continue
        if awaiting and not all(content.type == "function_result" for content in visible):
            return (
                f"Tool calls {sorted(map(str, awaiting))} must be followed by their results, "
                f"found {message.role} content {[content.type for content in visible]}"
            )
        awaiting -= {content.call_id for content in visible if content.type == "function_result"}
        awaiting |= {content.call_id for content in visible if content.type == "function_call"}
    return None


class StrictToolPairing(ChatMiddleware):
    """Reject requests that ``pairing_violation`` finds invalid, the way a strict provider does."""

    async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
        if violation := pairing_violation(context.messages):
            raise ProviderRejected(violation)
        await call_next()


class FailProviderCall(ChatMiddleware):
    """Fail the numbered provider calls (1-based, settlement requests included).

    The default failure is a plain ``RuntimeError``. Pass ``error`` to raise another exception instead, such as
    ``asyncio.CancelledError``.
    """

    def __init__(self, *call_numbers: int, error: BaseException | None = None) -> None:
        self.call_numbers = set(call_numbers)
        self.error = error
        self.calls = 0

    async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
        self.calls += 1
        if self.calls in self.call_numbers:
            raise self.error or RuntimeError("model down")
        await call_next()


class FailStreamAfter(ChatMiddleware):
    """Let the numbered streaming provider call yield some updates, then fail.

    Calls are counted like ``FailProviderCall`` counts them, settlement requests included. The default failure is a
    plain ``RuntimeError``. Pass ``error`` to raise another exception instead.
    """

    def __init__(self, call_number: int, *, updates: int = 1, error: BaseException | None = None) -> None:
        self.call_number = call_number
        self.updates = updates
        self.error = error
        self.calls = 0

    async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
        self.calls += 1
        await call_next()
        if self.calls != self.call_number:
            return
        inner = cast("ResponseStream[ChatResponseUpdate, ChatResponse]", context.result)

        async def failing() -> AsyncIterable[ChatResponseUpdate]:
            sent = 0
            async for update in inner:
                yield update
                sent += 1
                if sent >= self.updates:
                    break
            raise self.error or RuntimeError("stream died")

        context.result = ResponseStream(failing())


class FailStreamFinalization(ChatMiddleware):
    """Let the numbered streaming provider call deliver every update, then fail while it builds the final response."""

    def __init__(self, call_number: int) -> None:
        self.call_number = call_number
        self.calls = 0

    async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
        self.calls += 1
        await call_next()
        if self.calls != self.call_number:
            return
        inner = cast("ResponseStream[ChatResponseUpdate, ChatResponse]", context.result)

        def finalize(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
            raise RuntimeError("final response died")

        context.result = ResponseStream(inner, finalizer=finalize)


@dataclass
class RecordedRequest:
    """One provider request as the chat client received it."""

    tool_choice: Any
    conversation_id: Any
    messages: list[Message]
    background: Any = None

    @property
    def result_call_ids(self) -> list[str | None]:
        """Return the call id of every function result in the request, in order."""
        return [
            content.call_id
            for message in self.messages
            for content in message.contents
            if content.type == "function_result"
        ]


class RecordRequests(ChatMiddleware):
    """Record every provider request, settlement requests included."""

    def __init__(self) -> None:
        self.requests: list[RecordedRequest] = []

    async def process(self, context: ChatContext, call_next: Callable[[], Awaitable[None]]) -> None:
        options = context.options or {}
        self.requests.append(
            RecordedRequest(
                tool_choice=options.get("tool_choice"),
                conversation_id=options.get("conversation_id"),
                messages=list(context.messages),
                background=options.get("background"),
            )
        )
        await call_next()


def call(call_id: str, name: str, arguments: str = "{}", *, occurrence_id: str | None = None) -> Content:
    """Build a model-issued function call. ``occurrence_id`` tells repeated call ids apart."""
    content = Content.from_function_call(call_id=call_id, name=name, arguments=arguments)
    if occurrence_id is not None:
        content.id = occurrence_id
    return content


def script_turns(
    client: "MockBaseChatClient",
    *turns: Sequence[Content | str],
    stream: bool,
    conversation_id: str | Sequence[str | None] | None = None,
) -> None:
    """Script the next model turns of a streaming or non-streaming run.

    ``conversation_id`` is one id for every turn, or one id per turn. Settlement requests never stream, so they
    consume ``run_responses`` even in a streaming run.
    """
    turn_contents = [[Content.from_text(item) if isinstance(item, str) else item for item in turn] for turn in turns]
    ids = (
        [conversation_id] * len(turns)
        if conversation_id is None or isinstance(conversation_id, str)
        else conversation_id
    )
    if stream:
        client.streaming_responses = [
            [ChatResponseUpdate(contents=contents, role="assistant", finish_reason="stop", conversation_id=turn_id)]
            for contents, turn_id in zip(turn_contents, ids, strict=True)
        ]
    else:
        client.run_responses = [
            ChatResponse(messages=Message(role="assistant", contents=contents), conversation_id=turn_id)
            for contents, turn_id in zip(turn_contents, ids, strict=True)
        ]


def store_history_on_service(client: "MockBaseChatClient") -> None:
    """Make the mock client behave like a service that keeps the conversation."""
    client.STORES_BY_DEFAULT = True  # type: ignore[misc]  # ty: ignore[invalid-attribute-access]


def service_managed_agent(
    client: "MockBaseChatClient", tools: Sequence[Any], *middleware: ChatMiddleware
) -> tuple[Agent[Any], RecordRequests, AgentSession]:
    """Build an agent over a client whose service keeps the conversation, with every request recorded first."""
    store_history_on_service(client)
    recorder = RecordRequests()
    agent = Agent(client=client, tools=list(tools), middleware=[recorder, *middleware])
    return agent, recorder, agent.create_session()


async def run_agent(
    agent: Agent[Any],
    messages: AgentRunInputs | None,
    session: AgentSession,
    *,
    stream: bool,
    options: dict[str, Any] | None = None,
) -> AgentResponse[Any]:
    """Run the agent once, draining the stream when ``stream`` is set."""
    if not stream:
        return await agent.run(messages, session=session, options=options)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    response_stream = agent.run(messages, session=session, stream=True, options=options)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    async for _ in response_stream:
        pass
    return await response_stream.get_final_response()


def persist_and_reload(session: AgentSession) -> AgentSession:
    """Round-trip a session through JSON, the way a host that persists sessions does."""
    return AgentSession.from_dict(json.loads(json.dumps(session.to_dict())))


def approval_response_message(paused: AgentResponse[Any], *, approved: bool = True) -> Message:
    """Answer the approval request of a paused run, as a Host does when it resumes the run."""
    request = next(
        content
        for message in paused.messages
        for content in message.contents
        if content.type == "function_approval_request"
    )
    return Message(role="user", contents=[request.to_function_approval_response(approved=approved)])


def host_result_message(paused: AgentResponse[Any], result: str = "host result") -> Message:
    """Answer the Host-owned call that paused a mixed batch, as a Host does when it resumes the run."""
    pause = next(
        content
        for message in paused.messages
        for content in message.contents
        if content.type == "function_call" and content.user_input_request
    )
    assert pause.call_id is not None
    answer = Content.from_function_result(call_id=pause.call_id, result=result)
    answer.id = pause.id
    return Message(role="tool", contents=[answer])


def describe(messages: Iterable[Message]) -> list[str]:
    """Summarize messages as ``role:type[:call_id]`` strings for exact history assertions."""
    shapes: list[str] = []
    for message in messages:
        for content in message.contents:
            if content.type == "text":
                shapes.append(f"{message.role}:text:{content.text}")
            elif content.type in ("function_call", "function_result"):
                shapes.append(f"{message.role}:{content.type}:{content.call_id}")
            elif content.type in ("function_approval_request", "function_approval_response"):
                underlying = content.function_call
                shapes.append(f"{message.role}:{content.type}:{underlying.call_id if underlying else None}")
            else:
                shapes.append(f"{message.role}:{content.type}")
    return shapes


def layout(*specs: str) -> list[Message]:
    """Build messages from ``"role: token ..."`` strings.

    Tokens are ``call:ID``, ``result:ID``, ``request:ID`` (an approval request), ``approval:ID`` (an approval
    response), ``text`` and ``reasoning``.
    """
    messages: list[Message] = []
    for spec in specs:
        role, _, tokens = spec.partition(":")
        contents: list[Content] = []
        for token in tokens.split():
            kind, _, call_id = token.partition(":")
            if kind == "call":
                contents.append(call(call_id, "tool"))
            elif kind == "result":
                contents.append(Content.from_function_result(call_id=call_id, result="ok"))
            elif kind == "request":
                contents.append(
                    Content.from_function_approval_request(
                        id=f"approval-{call_id}",
                        function_call=call(call_id, "tool", occurrence_id=f"approval-{call_id}"),
                    )
                )
            elif kind == "approval":
                contents.append(
                    Content.from_function_approval_response(
                        approved=True, id=f"approval-{call_id}", function_call=call(call_id, "tool")
                    )
                )
            elif kind == "text":
                contents.append(Content.from_text("note"))
            elif kind == "reasoning":
                contents.append(Content.from_text_reasoning(text="thinking"))
            else:
                raise ValueError(f"Unknown layout token {token!r}")
        messages.append(Message(role=role.strip(), contents=contents))  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    return messages


def shape(messages: Iterable[Message]) -> list[str]:
    """Write messages in the notation that ``layout`` reads."""
    names = {"function_call": "call", "function_result": "result", "text": "text", "text_reasoning": "reasoning"}

    def token(content: Content) -> str:
        if content.type in ("function_approval_request", "function_approval_response"):
            kind = "request" if content.type == "function_approval_request" else "approval"
            return f"{kind}:{content.function_call.call_id if content.function_call else None}"
        if content.type in ("function_call", "function_result"):
            return f"{names[content.type]}:{content.call_id}"
        return names.get(content.type, content.type)

    return [f"{message.role}: {' '.join(token(content) for content in message.contents)}" for message in messages]


def settlement_record_messages(session: AgentSession) -> list[Message]:
    """Return the transcript messages held by the session's pending settlement record, serialized or not."""
    record = session.state.get(PENDING_SETTLEMENT_STATE_KEY)
    if record is None:
        return []
    return [
        item if isinstance(item, Message) else Message.from_dict(item)
        for run in record["runs"]
        for item in run["messages"]
    ]


def settlement_record_results(session: AgentSession) -> list[tuple[str | None, Any, str | None]]:
    """Return ``(call_id, result, exception)`` for every function result in the pending settlement record."""
    return [
        (content.call_id, content.result, content.exception)
        for message in settlement_record_messages(session)
        for content in message.contents
        if content.type == "function_result"
    ]
