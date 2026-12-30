# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio

from a2a.server.context import ServerCallContext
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
)
from a2a.types import Message as A2AMessage
from a2a_executor_persistence_test_helpers import RecordingChatClient
from agent_framework import Agent, InMemoryHistoryProvider, SessionStore
from pytest import mark, raises

from agent_framework_a2a import A2AExecutor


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
    principal: str,
    context_id: str,
    message_id: str,
    text: str,
) -> None:
    message = A2AMessage(
        message_id=message_id,
        context_id=context_id,
        role=Role.ROLE_USER,
        parts=[Part(text=text)],
    )
    await handler.on_message_send(
        SendMessageRequest(message=message),
        ServerCallContext(state={"principal": principal}),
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


@mark.parametrize("cancel", [False, True], ids=["failure", "cancellation"])
async def test_unsuccessful_turn_does_not_replace_last_persisted_session(cancel: bool) -> None:
    """A failed or cancelled request's partial working session is not stored."""
    client = RecordingChatClient(cancel_calls={2} if cancel else None, fail_calls=set() if cancel else {2})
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
        context_id="conversation-1",
        message_id="message-1",
        text="persisted turn",
    )
    await _send(
        handler,
        principal="alice",
        context_id="conversation-1",
        message_id="message-2",
        text="failed partial turn",
    )
    await _send(
        handler,
        principal="alice",
        context_id="conversation-1",
        message_id="message-3",
        text="retry after failure",
    )

    assert client.calls[2] == [
        ("user", "persisted turn"),
        ("assistant", "ok"),
        ("user", "retry after failure"),
    ]


async def test_overlapping_turns_for_one_session_are_serialized() -> None:
    """The second turn loads the first turn's stored snapshot instead of racing it."""
    client = RecordingChatClient(block_first_response=True)
    agent = Agent(client=client, name="session-test", context_providers=[InMemoryHistoryProvider()])
    executor = A2AExecutor(
        agent,
        session_store=SessionStore(),
        session_id_resolver=_session_id_resolver,
    )
    handler = _request_handler(executor)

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
            handler,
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
        handler,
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
