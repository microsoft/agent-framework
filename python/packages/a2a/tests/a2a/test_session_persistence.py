# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.events.event_queue import Event
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Part,
    Role,
    SendMessageRequest,
    Task,
    TaskState,
    TaskStatusUpdateEvent,
)
from a2a.types import Message as A2AMessage
from agent_framework import (
    Agent,
    AgentSession,
    BaseChatClient,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    InMemoryHistoryProvider,
    Message,
    ResponseStream,
    SessionStore,
)
from pytest import mark, raises

from agent_framework_a2a import A2AExecutor


class RecordingSessionStore(SessionStore):
    """Track writes while retaining the real in-memory snapshot behavior."""

    def __init__(self) -> None:
        super().__init__()
        self.write_ids: list[str] = []

    async def set(self, session_id: str, session: AgentSession) -> None:
        self.write_ids.append(session_id)
        await super().set(session_id, session)


class RecordingChatClient(BaseChatClient[ChatOptions[Any]]):
    """A local chat client that records each request and returns a fixed response."""

    def __init__(
        self,
        *,
        block_first_response: bool = False,
        fail_calls: set[int] | None = None,
        cancel_calls: set[int] | None = None,
    ) -> None:
        super().__init__()
        self.calls: list[list[tuple[str, str]]] = []
        self.block_first_response = block_first_response
        self.fail_calls = fail_calls or set()
        self.cancel_calls = cancel_calls or set()
        self.first_response_started = asyncio.Event()
        self.release_first_response = asyncio.Event()
        if not block_first_response:
            self.release_first_response.set()

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool = False,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Any:
        del options, kwargs
        self.calls.append([(message.role, message.text) for message in messages])
        call_number = len(self.calls)
        response_id = f"response-{call_number}"

        async def _wait_or_fail() -> None:
            if call_number == 1 and self.block_first_response:
                self.first_response_started.set()
                await self.release_first_response.wait()
            if call_number in self.cancel_calls:
                raise asyncio.CancelledError
            if call_number in self.fail_calls:
                raise RuntimeError("controlled local test failure")

        if stream:

            async def _stream() -> AsyncIterator[ChatResponseUpdate]:
                await _wait_or_fail()
                yield ChatResponseUpdate(
                    role="assistant",
                    contents=[Content.from_text(text="ok")],
                    response_id=response_id,
                )

            return ResponseStream(_stream(), finalizer=ChatResponse.from_updates)

        async def _response() -> ChatResponse:
            await _wait_or_fail()
            return ChatResponse(messages=[Message(role="assistant", contents=["ok"])], response_id=response_id)

        return _response()


def _session_id_resolver(call_context: ServerCallContext, context_id: str) -> str:
    """Build a test store key from trusted, server-populated caller state."""
    principal = call_context.state.get("principal")
    if not isinstance(principal, str) or not principal:
        raise PermissionError("A trusted caller principal is required.")
    return f"{principal}:{context_id}"


def _request_handler(executor: A2AExecutor) -> DefaultRequestHandler:
    card = AgentCard(
        name="session-test",
        description="A local session persistence test agent.",
        version="1",
        capabilities=AgentCapabilities(streaming=True),
        supported_interfaces=[
            AgentInterface(url="http://localhost/", protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        skills=[AgentSkill(id="session", name="Session", description="Session persistence test", tags=["test"])],
        default_input_modes=["text"],
        default_output_modes=["text"],
    )
    return DefaultRequestHandler(agent_executor=executor, task_store=InMemoryTaskStore(), agent_card=card)


async def _send(
    handler: DefaultRequestHandler,
    *,
    principal: str | None,
    context_id: str,
    message_id: str,
    text: str,
) -> Task | A2AMessage:
    message = A2AMessage(
        message_id=message_id,
        context_id=context_id,
        role=Role.ROLE_USER,
        parts=[Part(text=text)],
    )
    call_state = {} if principal is None else {"principal": principal}
    return await handler.on_message_send(
        SendMessageRequest(message=message),
        ServerCallContext(state=call_state),
    )


@mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
async def test_opt_in_session_store_restores_same_callers_context(stream: bool) -> None:
    """A reused A2A context restores its full session for both executor run modes."""
    client = RecordingChatClient()
    agent = Agent(client=client, name="session-test", context_providers=[InMemoryHistoryProvider()])
    executor = A2AExecutor(
        agent,
        stream=stream,
        session_store=SessionStore(),
        session_id_resolver=_session_id_resolver,
    )
    handler = _request_handler(executor)

    await _send(
        handler,
        principal="alice",
        context_id="conversation-1",
        message_id="message-1",
        text="my name is Bob",
    )
    await _send(
        handler,
        principal="alice",
        context_id="conversation-1",
        message_id="message-2",
        text="what is my name?",
    )

    assert client.calls[1] == [
        ("user", "my name is Bob"),
        ("assistant", "ok"),
        ("user", "what is my name?"),
    ]


async def test_opt_in_session_store_isolates_callers_reusing_context_id() -> None:
    """A trusted caller scope prevents another caller's session from being restored."""
    client = RecordingChatClient()
    agent = Agent(client=client, name="session-test", context_providers=[InMemoryHistoryProvider()])
    executor = A2AExecutor(
        agent,
        session_store=SessionStore(),
        session_id_resolver=_session_id_resolver,
    )
    handler = _request_handler(executor)

    await _send(
        handler,
        principal="alice",
        context_id="shared-context",
        message_id="alice-1",
        text="Alice's private phrase",
    )
    await _send(
        handler,
        principal="bob",
        context_id="shared-context",
        message_id="bob-1",
        text="Bob's first message",
    )
    await _send(
        handler,
        principal="alice",
        context_id="shared-context",
        message_id="alice-2",
        text="continue",
    )

    assert client.calls[1] == [("user", "Bob's first message")]
    assert client.calls[2] == [
        ("user", "Alice's private phrase"),
        ("assistant", "ok"),
        ("user", "continue"),
    ]


async def test_default_executor_does_not_persist_sessions() -> None:
    """Without an explicit store, repeated context IDs keep the existing stateless behavior."""
    client = RecordingChatClient()
    agent = Agent(client=client, name="session-test", context_providers=[InMemoryHistoryProvider()])
    handler = _request_handler(A2AExecutor(agent))

    await _send(
        handler,
        principal="alice",
        context_id="conversation-1",
        message_id="message-1",
        text="first turn",
    )
    await _send(
        handler,
        principal="alice",
        context_id="conversation-1",
        message_id="message-2",
        text="second turn",
    )

    assert client.calls[1] == [("user", "second turn")]


async def test_opt_in_new_context_starts_a_fresh_conversation() -> None:
    """A new A2A context ID does not reuse an existing caller session."""
    client = RecordingChatClient()
    agent = Agent(client=client, name="session-test", context_providers=[InMemoryHistoryProvider()])
    handler = _request_handler(
        A2AExecutor(
            agent,
            session_store=SessionStore(),
            session_id_resolver=_session_id_resolver,
        )
    )

    await _send(
        handler,
        principal="alice",
        context_id="conversation-1",
        message_id="message-1",
        text="old conversation",
    )
    await _send(
        handler,
        principal="alice",
        context_id="conversation-2",
        message_id="message-2",
        text="new conversation",
    )

    assert client.calls[1] == [("user", "new conversation")]


async def test_missing_trusted_principal_fails_closed_without_storing_a_session() -> None:
    """A missing authenticated caller identity fails the request before agent or store work."""
    client = RecordingChatClient()
    session_store = RecordingSessionStore()
    agent = Agent(client=client, name="session-test", context_providers=[InMemoryHistoryProvider()])
    handler = _request_handler(
        A2AExecutor(
            agent,
            session_store=session_store,
            session_id_resolver=_session_id_resolver,
        )
    )

    result = await _send(
        handler,
        principal=None,
        context_id="conversation-1",
        message_id="message-1",
        text="must not run without an authenticated principal",
    )

    assert isinstance(result, Task)
    assert result.status.state == TaskState.TASK_STATE_FAILED
    assert client.calls == []
    assert session_store.write_ids == []


@mark.parametrize("cancel", [False, True], ids=["failure", "cancellation"])
async def test_unsuccessful_turn_does_not_replace_last_persisted_session(cancel: bool) -> None:
    """A failed or cancelled request's partial working session is not stored."""
    client = RecordingChatClient(cancel_calls={2} if cancel else None, fail_calls=set() if cancel else {2})
    session_store = RecordingSessionStore()
    agent = Agent(client=client, name="session-test", context_providers=[InMemoryHistoryProvider()])
    executor = A2AExecutor(
        agent,
        session_store=session_store,
        session_id_resolver=_session_id_resolver,
    )
    handler = _request_handler(executor)

    await _send(
        handler,
        principal="alice",
        context_id="conversation-1",
        message_id="message-1",
        text="persisted turn",
    )
    assert session_store.write_ids == ["alice:conversation-1"]
    await _send(
        handler,
        principal="alice",
        context_id="conversation-1",
        message_id="message-2",
        text="failed partial turn",
    )
    assert session_store.write_ids == ["alice:conversation-1"]
    await _send(
        handler,
        principal="alice",
        context_id="conversation-1",
        message_id="message-3",
        text="retry after failure",
    )

    assert session_store.write_ids == ["alice:conversation-1", "alice:conversation-1"]
    assert client.calls[2] == [
        ("user", "persisted turn"),
        ("assistant", "ok"),
        ("user", "retry after failure"),
    ]


async def test_overlapping_turns_for_one_session_are_serialized() -> None:
    """Executors sharing a store serialize the same session's turns."""
    client = RecordingChatClient(block_first_response=True)
    agent = Agent(client=client, name="session-test", context_providers=[InMemoryHistoryProvider()])
    session_store = SessionStore()
    handler = _request_handler(
        A2AExecutor(agent, session_store=session_store, session_id_resolver=_session_id_resolver)
    )
    second_handler = _request_handler(
        A2AExecutor(agent, session_store=session_store, session_id_resolver=_session_id_resolver)
    )

    first = asyncio.create_task(
        _send(
            handler,
            principal="alice",
            context_id="conversation-1",
            message_id="message-1",
            text="first overlapping turn",
        )
    )
    await asyncio.wait_for(client.first_response_started.wait(), timeout=1)
    second = asyncio.create_task(
        _send(
            second_handler,
            principal="alice",
            context_id="conversation-1",
            message_id="message-2",
            text="second overlapping turn",
        )
    )
    try:
        with raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(second), timeout=0.05)
    finally:
        client.release_first_response.set()
        await asyncio.gather(first, second)

    await _send(
        second_handler,
        principal="alice",
        context_id="conversation-1",
        message_id="message-3",
        text="verify persisted turns",
    )
    assert client.calls[1] == [
        ("user", "first overlapping turn"),
        ("assistant", "ok"),
        ("user", "second overlapping turn"),
    ]
    assert client.calls[2] == [
        ("user", "first overlapping turn"),
        ("assistant", "ok"),
        ("user", "second overlapping turn"),
        ("assistant", "ok"),
        ("user", "verify persisted turns"),
    ]


async def test_cancellation_during_save_keeps_same_session_locked() -> None:
    """A started save settles before cancellation and the next turn can proceed."""
    save_started = asyncio.Event()
    release_save = asyncio.Event()
    second_resolved = asyncio.Event()

    class BlockingStore(SessionStore):
        async def set(self, session_id: str, session: AgentSession) -> None:
            if not save_started.is_set():
                save_started.set()
                await release_save.wait()
            await super().set(session_id, session)

    class RecordingQueue(EventQueue):
        def __init__(self) -> None:
            self.states: list[int] = []

        async def enqueue_event(self, event: Event) -> None:
            if isinstance(event, TaskStatusUpdateEvent):
                self.states.append(event.status.state)

    def resolve(call_context: ServerCallContext, context_id: str) -> str:
        if call_context.state.get("second"):
            second_resolved.set()
        return _session_id_resolver(call_context, context_id)

    def context(text: str, *, second: bool = False) -> RequestContext:
        return RequestContext(
            call_context=ServerCallContext(state={"principal": "alice", "second": second}),
            request=SendMessageRequest(message=A2AMessage(role=Role.ROLE_USER, parts=[Part(text=text)])),
            context_id="conversation-1",
        )

    client = RecordingChatClient()
    agent = Agent(client=client, name="session-test", context_providers=[InMemoryHistoryProvider()])
    executor = A2AExecutor(agent, session_store=BlockingStore(), session_id_resolver=resolve)
    first_queue = RecordingQueue()
    first = asyncio.create_task(executor.execute(context("completed first turn"), first_queue))
    try:
        await asyncio.wait_for(save_started.wait(), timeout=1)
        first.cancel()
        # Queue a checkpoint behind the cancellation so a second cancel interrupts the drain.
        checkpoint = asyncio.Event()
        asyncio.get_running_loop().call_soon(checkpoint.set)
        await asyncio.wait_for(checkpoint.wait(), timeout=1)
        first.cancel()

        async with asyncio.timeout(1), asyncio.TaskGroup() as turns:
            second_queue = RecordingQueue()
            turns.create_task(executor.execute(context("next turn", second=True), second_queue))
            await asyncio.wait_for(second_resolved.wait(), timeout=1)
            assert client.calls == [[("user", "completed first turn")]]
            assert not first.done()
            release_save.set()
        assert second_queue.states[-1] == TaskState.TASK_STATE_COMPLETED
    finally:
        release_save.set()
        await asyncio.wait_for(first, timeout=1)

    assert first_queue.states[-1] == TaskState.TASK_STATE_CANCELED
    assert client.calls[1] == [("user", "completed first turn"), ("assistant", "ok"), ("user", "next turn")]


async def test_overlapping_independent_sessions_are_not_serialized() -> None:
    """A blocked turn does not hold the lock for another caller or context."""
    client = RecordingChatClient(block_first_response=True)
    agent = Agent(client=client, name="session-test", context_providers=[InMemoryHistoryProvider()])
    handler = _request_handler(
        A2AExecutor(
            agent,
            session_store=SessionStore(),
            session_id_resolver=_session_id_resolver,
        )
    )

    first = asyncio.create_task(
        _send(
            handler,
            principal="alice",
            context_id="conversation-1",
            message_id="message-1",
            text="blocked session",
        )
    )
    await asyncio.wait_for(client.first_response_started.wait(), timeout=1)
    second = asyncio.create_task(
        _send(
            handler,
            principal="bob",
            context_id="conversation-2",
            message_id="message-2",
            text="independent session",
        )
    )
    try:
        await asyncio.wait_for(second, timeout=1)
        assert client.calls[1] == [("user", "independent session")]
    finally:
        client.release_first_response.set()
        await first


def test_session_store_requires_explicit_caller_scoping() -> None:
    """Persistence cannot silently use a caller-controlled context ID as its store key."""
    agent = Agent(client=RecordingChatClient(), name="session-test")
    with raises(ValueError, match="session_id_resolver"):
        A2AExecutor(agent, session_store=SessionStore())
