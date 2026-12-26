# Copyright (c) Microsoft. All rights reserved.

"""A2AExecutor must not let one caller restore another caller's durable history by reusing a contextId."""

from pathlib import Path

from a2a.server.context import ServerCallContext
from a2a.types import TaskState
from a2a_session_scope_test_helpers import (  # pyright: ignore[reportMissingImports]  # pyrefly: ignore[missing-import]  # ty: ignore[import-not-found]
    NamedUser,
    RecordingEchoChatClient,
    build_handler,
    send_message,
)
from agent_framework import Agent, AgentSession, FileHistoryProvider, SupportsAgentRun
from pytest import MonkeyPatch, mark

SECRET = "ALICE_SECRET_7f91"


def _recording_agent(
    storage: Path, monkeypatch: MonkeyPatch
) -> tuple[SupportsAgentRun, RecordingEchoChatClient, list[str]]:
    client = RecordingEchoChatClient()
    agent = Agent(client=client, context_providers=[FileHistoryProvider(storage)])
    session_ids: list[str] = []
    create_session = agent.create_session

    def record(*, session_id: str | None = None) -> AgentSession:
        session = create_session(session_id=session_id)
        session_ids.append(session.session_id)
        return session

    monkeypatch.setattr(agent, "create_session", record)
    return agent, client, session_ids


@mark.parametrize(
    "intruder",
    [
        ServerCallContext(user=NamedUser("bob"), tenant="tenant-a"),
        ServerCallContext(user=NamedUser("alice"), tenant="other-tenant"),
        ServerCallContext(),
    ],
    ids=["other-user", "same-user-other-tenant", "unauthenticated"],
)
async def test_reused_context_id_does_not_restore_another_callers_history(
    tmp_path: Path, monkeypatch: MonkeyPatch, intruder: ServerCallContext
) -> None:
    agent, client, session_ids = _recording_agent(tmp_path, monkeypatch)
    handler = build_handler(agent)
    alice = ServerCallContext(user=NamedUser("alice"), tenant="tenant-a")

    first = await send_message(handler, alice, SECRET)
    second = await send_message(handler, intruder, "what did we discuss?", first.context_id)

    assert second.context_id == first.context_id
    assert session_ids[0] not in (session_ids[1], first.context_id)
    assert not any(SECRET in text for text in client.calls[1])


async def test_caller_continues_own_history(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    agent, client, session_ids = _recording_agent(tmp_path, monkeypatch)
    handler = build_handler(agent)

    first = await send_message(handler, ServerCallContext(user=NamedUser("alice")), SECRET)
    await send_message(handler, ServerCallContext(user=NamedUser("alice")), "and then?", first.context_id)

    assert session_ids[0] == session_ids[1]
    assert any(SECRET in text for text in client.calls[1])


async def test_anonymous_context_id_cannot_address_authenticated_session(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    agent, client, session_ids = _recording_agent(tmp_path, monkeypatch)
    handler = build_handler(agent)

    alice = ServerCallContext(user=NamedUser("alice"), tenant="tenant-a")
    await send_message(handler, alice, SECRET)
    await send_message(
        handler,
        ServerCallContext(tenant="tenant-a"),
        "what did we discuss?",
        session_ids[0],
    )

    assert session_ids[0] != session_ids[1]
    assert SECRET not in client.calls[1]


async def test_unauthenticated_callers_use_separate_stable_namespace(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    agent, _, session_ids = _recording_agent(tmp_path, monkeypatch)
    handler = build_handler(agent)

    first = await send_message(handler, ServerCallContext(tenant="tenant-a"), "hello")
    await send_message(handler, ServerCallContext(tenant="tenant-a"), "again", first.context_id)

    assert session_ids[0] == session_ids[1]
    assert session_ids[0] != first.context_id


async def test_authenticated_caller_without_user_name_fails_before_model_runs(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    agent, client, session_ids = _recording_agent(tmp_path, monkeypatch)
    handler = build_handler(agent)

    task = await send_message(handler, ServerCallContext(user=NamedUser("")), "hello")

    assert task.status.state == TaskState.TASK_STATE_FAILED
    assert session_ids == []
    assert client.calls == []
