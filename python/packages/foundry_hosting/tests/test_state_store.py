# Copyright (c) Microsoft. All rights reserved.
import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from agent_framework import AgentSession, WorkflowCheckpoint, WorkflowCheckpointException
from agent_framework._workflows._checkpoint_encoding import encode_checkpoint_value
from azure.ai.agentserver.core import AgentConfig, FoundryAgentRequestContext
from azure.ai.agentserver.core.storage import FoundryStateStore

from agent_framework_foundry_hosting import AgentSessionConflictError, ContextScopedStoreProvider, StoreProvider
from agent_framework_foundry_hosting._shared import (
    AgentSessionStoreProvider,
    CheckpointStoreProvider,
    FoundryAgentSessionStore,
    FoundryCheckpointStore,
    _FoundryStateStoreCache,  # pyright: ignore[reportPrivateUsage]
)


@dataclass
class _NotAllowed:
    """A type outside the built-in safe set, standing in for an application type."""

    value: int


def _checkpoint(
    checkpoint_id: str,
    *,
    workflow_name: str = "workflow",
    timestamp: str = "2026-01-01T00:00:00+00:00",
    previous_checkpoint_id: str | None = None,
) -> WorkflowCheckpoint:
    return WorkflowCheckpoint(
        workflow_name=workflow_name,
        graph_signature_hash="graph-hash",
        checkpoint_id=checkpoint_id,
        previous_checkpoint_id=previous_checkpoint_id,
        timestamp=timestamp,
    )


def _store() -> MagicMock:
    store = MagicMock()
    store.__aenter__ = AsyncMock(return_value=store)
    store.__aexit__ = AsyncMock(return_value=None)
    store.create_item = AsyncMock(return_value=SimpleNamespace(etag="etag-1"))
    store.set_item = AsyncMock(return_value=SimpleNamespace(etag="etag-2"))
    store.get_item = AsyncMock()
    store.list_keys = AsyncMock()
    store.delete_item = AsyncMock()
    return store


def _config(*, is_hosted: bool, session_id: str | None = None) -> AgentConfig:
    return AgentConfig(
        agent_name="",
        agent_version="",
        agent_id="",
        is_hosted=is_hosted,
        project_endpoint="",
        project_id="",
        session_id=session_id if session_id is not None else ("sandbox-1" if is_hosted else ""),
        port=8088,
        appinsights_connection_string="",
        otlp_endpoint="",
        sse_keepalive_interval=0,
    )


def _platform_context(
    call_id: str = "call-1", user_id: str = "user-1", session_id: str = "sandbox-1"
) -> FoundryAgentRequestContext:
    return FoundryAgentRequestContext(call_id=call_id, user_id=user_id, session_id=session_id)


def test_storage_providers_use_public_abstraction() -> None:
    assert issubclass(CheckpointStoreProvider, ContextScopedStoreProvider)
    assert not issubclass(CheckpointStoreProvider, StoreProvider)
    assert issubclass(AgentSessionStoreProvider, StoreProvider)


async def test_save_uses_context_scoped_store() -> None:
    store = _store()
    checkpoint = _checkpoint("checkpoint-1")

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ) as get_or_create:
        result = await FoundryCheckpointStore("context-1", _platform_context()).save(checkpoint)

    assert result == "checkpoint-1"
    get_or_create.assert_awaited_once_with("checkpoints/context-1", user_isolation=True)
    store.set_item.assert_awaited_once_with("checkpoint-1", checkpoint.to_dict(), call_id="call-1")


async def test_load_returns_checkpoint() -> None:
    store = _store()
    checkpoint = _checkpoint("checkpoint-1")
    store.get_item = AsyncMock(return_value=SimpleNamespace(value=checkpoint.to_dict()))

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ):
        result = await FoundryCheckpointStore("context-1", _platform_context()).load("checkpoint-1")

    assert result == checkpoint
    store.get_item.assert_awaited_once_with("checkpoint-1", call_id="call-1")


async def test_load_restricts_checkpoint_deserialization() -> None:
    """A checkpoint value naming a type outside the allow set is refused.

    The file and Cosmos checkpoint stores both restrict deserialization this
    way; this store reaches the same decoder, so it restricts it too.
    """
    store = _store()
    checkpoint = _checkpoint("checkpoint-1")
    value = checkpoint.to_dict()
    value["state"] = encode_checkpoint_value({"payload": _NotAllowed(7)})
    store.get_item = AsyncMock(return_value=SimpleNamespace(value=value))

    with (
        patch(
            "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
            new=AsyncMock(return_value=store),
        ),
        pytest.raises(WorkflowCheckpointException),
    ):
        await FoundryCheckpointStore("context-1", _platform_context()).load("checkpoint-1")


async def test_load_accepts_a_declared_checkpoint_type() -> None:
    """A caller can still name the types its checkpoints carry."""
    store = _store()
    checkpoint = _checkpoint("checkpoint-1")
    value = checkpoint.to_dict()
    value["state"] = encode_checkpoint_value({"payload": _NotAllowed(7)})
    store.get_item = AsyncMock(return_value=SimpleNamespace(value=value))

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ):
        result = await FoundryCheckpointStore(
            "context-1",
            _platform_context(),
            allowed_checkpoint_types=[f"{_NotAllowed.__module__}:{_NotAllowed.__qualname__}"],
        ).load("checkpoint-1")

    assert result.state["payload"].value == 7


async def test_list_checkpoints_restricts_checkpoint_deserialization() -> None:
    store = _store()
    checkpoint = _checkpoint("checkpoint-1")
    value = checkpoint.to_dict()
    value["state"] = encode_checkpoint_value({"payload": _NotAllowed(7)})
    store.list_keys = AsyncMock(
        return_value=SimpleNamespace(keys=[SimpleNamespace(key="checkpoint-1")], has_more=False, last_id=None)
    )
    store.get_item = AsyncMock(return_value=SimpleNamespace(value=value))

    with (
        patch(
            "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
            new=AsyncMock(return_value=store),
        ),
        pytest.raises(WorkflowCheckpointException),
    ):
        await FoundryCheckpointStore("context-1", _platform_context()).list_checkpoints(workflow_name="workflow")


async def test_provider_forwards_allowed_checkpoint_types() -> None:
    """A hosted app reaches the option through the provider it actually gets.

    `ResponsesHostServer` builds a `CheckpointStoreProvider` itself on the default
    path, so an option only settable on the store would be out of reach there.
    """
    store = _store()
    checkpoint = _checkpoint("checkpoint-1")
    value = checkpoint.to_dict()
    value["state"] = encode_checkpoint_value({"payload": _NotAllowed(7)})
    store.get_item = AsyncMock(return_value=SimpleNamespace(value=value))

    provider = CheckpointStoreProvider(
        allowed_checkpoint_types=[f"{_NotAllowed.__module__}:{_NotAllowed.__qualname__}"]
    )
    storage = provider.get_store(
        config=_config(is_hosted=False),
        context_id="context-1",
        platform_context=_platform_context(),
    )

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ):
        result = await storage.load("checkpoint-1")

    assert result.state["payload"].value == 7


async def test_provider_restricts_by_default() -> None:
    """Without the option the provider's stores restrict, as before."""
    store = _store()
    checkpoint = _checkpoint("checkpoint-1")
    value = checkpoint.to_dict()
    value["state"] = encode_checkpoint_value({"payload": _NotAllowed(7)})
    store.get_item = AsyncMock(return_value=SimpleNamespace(value=value))

    storage = CheckpointStoreProvider().get_store(
        config=_config(is_hosted=False),
        context_id="context-1",
        platform_context=_platform_context(),
    )

    with (
        patch(
            "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
            new=AsyncMock(return_value=store),
        ),
        pytest.raises(WorkflowCheckpointException),
    ):
        await storage.load("checkpoint-1")


async def test_load_raises_for_missing_checkpoint() -> None:
    store = _store()
    store.get_item = AsyncMock(return_value=None)

    with (
        patch(
            "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
            new=AsyncMock(return_value=store),
        ),
        pytest.raises(WorkflowCheckpointException, match="No checkpoint found with ID missing"),
    ):
        await FoundryCheckpointStore("context-1", _platform_context()).load("missing")


async def test_list_checkpoints_paginates_and_filters_by_workflow() -> None:
    store = _store()
    matching = _checkpoint("checkpoint-1")
    other = _checkpoint("checkpoint-2", workflow_name="other")
    store.list_keys = AsyncMock(
        side_effect=[
            SimpleNamespace(keys=[SimpleNamespace(key="checkpoint-1")], has_more=True, last_id="cursor-1"),
            SimpleNamespace(
                keys=[SimpleNamespace(key="deleted"), SimpleNamespace(key="checkpoint-2")], has_more=False, last_id=None
            ),
        ]
    )
    store.get_item = AsyncMock(
        side_effect=[
            SimpleNamespace(value=matching.to_dict()),
            None,
            SimpleNamespace(value=other.to_dict()),
        ]
    )

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ):
        result = await FoundryCheckpointStore("context-1", _platform_context()).list_checkpoints(
            workflow_name="workflow"
        )

    assert result == [matching]
    assert store.list_keys.await_args_list[0].kwargs == {"after": None, "call_id": "call-1"}
    assert store.list_keys.await_args_list[1].kwargs == {"after": "cursor-1", "call_id": "call-1"}
    assert all(call.kwargs == {"call_id": "call-1"} for call in store.get_item.await_args_list)


@pytest.mark.parametrize(("deleted_id", "expected"), [("item-id", True), (None, False)])
async def test_delete_reports_whether_checkpoint_existed(deleted_id: str | None, expected: bool) -> None:
    store = _store()
    store.delete_item = AsyncMock(return_value=SimpleNamespace(id=deleted_id))

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ):
        result = await FoundryCheckpointStore("context-1", _platform_context()).delete("checkpoint-1")

    assert result is expected
    store.delete_item.assert_awaited_once_with("checkpoint-1", call_id="call-1")


async def test_get_latest_uses_timestamp_and_list_ids_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = FoundryCheckpointStore("context-1", _platform_context())
    older = _checkpoint("older", timestamp="2026-01-01T00:00:00+00:00")
    newer = _checkpoint("newer", timestamp="2026-01-02T00:00:00+00:00")
    monkeypatch.setattr(storage, "list_checkpoints", AsyncMock(return_value=[newer, older]))

    assert await storage.get_latest(workflow_name="workflow") == newer
    assert await storage.list_checkpoint_ids(workflow_name="workflow") == ["newer", "older"]


@pytest.mark.parametrize("list_order", [("parent", "child", "grandchild"), ("grandchild", "child", "parent")])
async def test_get_latest_resolves_timestamp_ties_through_lineage(
    monkeypatch: pytest.MonkeyPatch, list_order: tuple[str, ...]
) -> None:
    storage = FoundryCheckpointStore("context-1", _platform_context())
    timestamp = "2026-01-02T00:00:00+00:00"
    checkpoints = {
        "older": _checkpoint("older", timestamp="2026-01-01T00:00:00+00:00"),
        "parent": _checkpoint("parent", timestamp=timestamp, previous_checkpoint_id="older"),
        "child": _checkpoint("child", timestamp=timestamp, previous_checkpoint_id="parent"),
        "grandchild": _checkpoint("grandchild", timestamp=timestamp, previous_checkpoint_id="child"),
    }
    listed = [checkpoints["older"], *(checkpoints[checkpoint_id] for checkpoint_id in list_order)]
    monkeypatch.setattr(storage, "list_checkpoints", AsyncMock(return_value=listed))

    latest = await storage.get_latest(workflow_name="workflow")

    assert latest is not None
    assert latest.checkpoint_id == "grandchild"


@pytest.mark.parametrize("list_order", [("leaf-a", "leaf-b"), ("leaf-b", "leaf-a")])
async def test_get_latest_breaks_ties_between_unsuperseded_checkpoints_by_id(
    monkeypatch: pytest.MonkeyPatch, list_order: tuple[str, ...]
) -> None:
    storage = FoundryCheckpointStore("context-1", _platform_context())
    timestamp = "2026-01-02T00:00:00+00:00"
    checkpoints = {
        "leaf-a": _checkpoint("leaf-a", timestamp=timestamp, previous_checkpoint_id="older"),
        "leaf-b": _checkpoint("leaf-b", timestamp=timestamp, previous_checkpoint_id="older"),
    }
    listed = [
        _checkpoint("older", timestamp="2026-01-01T00:00:00+00:00"),
        *(checkpoints[checkpoint_id] for checkpoint_id in list_order),
    ]
    monkeypatch.setattr(storage, "list_checkpoints", AsyncMock(return_value=listed))

    latest = await storage.get_latest(workflow_name="workflow")

    assert latest is not None
    assert latest.checkpoint_id == "leaf-b"


@pytest.mark.parametrize(
    ("parent_timestamp", "child_timestamp", "expected_id"),
    [
        ("2026-01-01T00:00:00", "2026-01-02T00:00:00+00:00", "child"),
        ("2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00", "child"),
        ("2026-01-01T00:00:00", "2026-01-01T00:00:00+00:00", "child"),
        ("2026-01-01T00:00:00", "2026-01-01T01:00:00+01:00", "child"),
        ("2026-01-02T01:00:00+02:00", "2026-01-02T00:00:00", "child"),
        ("2026-01-02T00:00:00", "2026-01-01T00:00:00+00:00", "parent"),
    ],
)
@pytest.mark.parametrize("reverse_save_order", [False, True])
async def test_get_latest_accepts_mixed_naive_and_aware_timestamps_after_save(
    parent_timestamp: str, child_timestamp: str, expected_id: str, reverse_save_order: bool
) -> None:
    store = _store()
    checkpoints = [
        _checkpoint("parent", timestamp=parent_timestamp),
        _checkpoint("child", timestamp=child_timestamp, previous_checkpoint_id="parent"),
    ]
    if reverse_save_order:
        checkpoints.reverse()
    store.list_keys.return_value = SimpleNamespace(
        keys=[SimpleNamespace(key=checkpoint.checkpoint_id) for checkpoint in checkpoints],
        has_more=False,
        last_id=None,
    )
    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ):
        storage = FoundryCheckpointStore("context-1", _platform_context())
        for checkpoint in checkpoints:
            await storage.save(checkpoint)
        saved = {call.args[0]: call.args[1] for call in store.set_item.await_args_list}
        store.get_item.side_effect = [
            SimpleNamespace(value=saved[checkpoint.checkpoint_id]) for checkpoint in checkpoints
        ]
        latest = await storage.get_latest(workflow_name="workflow")

    assert latest is not None
    assert latest.checkpoint_id == expected_id
    assert saved["parent"]["timestamp"] == parent_timestamp
    assert saved["child"]["timestamp"] == child_timestamp


async def test_get_latest_returns_none_when_no_checkpoints_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = FoundryCheckpointStore("context-1", _platform_context())
    monkeypatch.setattr(storage, "list_checkpoints", AsyncMock(return_value=[]))

    assert await storage.get_latest(workflow_name="workflow") is None


@pytest.mark.parametrize("is_hosted", [True, False])
def test_checkpoint_storage_provider_creates_request_scoped_storage(is_hosted: bool) -> None:
    provider = CheckpointStoreProvider()
    config = _config(is_hosted=is_hosted)
    first_context = _platform_context("call-1")
    second_context = _platform_context("call-2")

    first = provider.get_store(config=config, context_id="context-1", platform_context=first_context)
    second = provider.get_store(config=config, context_id="context-1", platform_context=second_context)

    assert type(first) is FoundryCheckpointStore
    assert type(second) is FoundryCheckpointStore
    assert second is not first
    assert first.platform_context is first_context
    assert second.platform_context is second_context


@pytest.mark.parametrize(
    "create_store",
    [
        lambda: FoundryCheckpointStore("", _platform_context()),
        lambda: CheckpointStoreProvider().get_store(
            config=_config(is_hosted=True), context_id="", platform_context=_platform_context()
        ),
    ],
)
def test_checkpoint_stores_require_context_id(create_store: Callable[[], Any]) -> None:
    with pytest.raises(ValueError, match="context_id must be provided"):
        create_store()


async def test_set_agent_session_uses_scoped_store() -> None:
    store = _store()
    session = AgentSession(session_id="agent-session-1")
    session.state["turn_count"] = 2

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ) as get_or_create:
        await FoundryAgentSessionStore(_platform_context()).set("storage-session-1", session)

    get_or_create.assert_awaited_once_with("agent_sessions", user_isolation=True)
    store.set_item.assert_awaited_once_with("storage-session-1", session.to_dict(), call_id="call-1")


async def test_agent_session_provider_selects_a_separate_logical_store() -> None:
    store = _store()
    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ) as get_or_create:
        provider = AgentSessionStoreProvider(store_name="invocation_sessions")
        storage = provider.get_store(config=_config(is_hosted=False), platform_context=_platform_context())
        await storage.set("storage-key", AgentSession(session_id="runtime-id"))

    get_or_create.assert_awaited_once_with("invocation_sessions", user_isolation=True)
    assert store.set_item.call_args.args[1]["session_id"] == "runtime-id"


async def test_hosted_invocation_store_is_scoped_and_ignores_legacy_state() -> None:
    context = _platform_context()
    key = '["sandbox-1","user-1"]'
    legacy = await FoundryStateStore.get_or_create("invocation_sessions", user_isolation=True)
    old_session = AgentSession(session_id=key)
    old_session.state["legacy"] = True
    async with legacy:
        await legacy.create_item(key, old_session.to_dict(), call_id=context.call_id)

    config = _config(is_hosted=True)
    invocations = AgentSessionStoreProvider(store_name="invocation_sessions").get_store(
        config=config, platform_context=context
    )
    responses = AgentSessionStoreProvider().get_store(config=config, platform_context=context)
    assert await invocations.get(key) is None
    assert await responses.get(key) is None

    fresh = AgentSession(session_id=key)
    fresh.state["new"] = True
    await invocations.set(key, fresh)
    restored_store = AgentSessionStoreProvider(store_name="invocation_sessions").get_store(
        config=config, platform_context=context
    )
    restored = await restored_store.get(key)
    assert restored is not None and restored.state == {"new": True}
    assert await responses.get(key) is None
    async with legacy:
        legacy_item = await legacy.get_item(key, call_id=context.call_id)
        assert legacy_item is not None and legacy_item.value == old_session.to_dict()


@pytest.mark.parametrize("store_name", ["", " \t", 123])
def test_session_store_name_must_be_nonempty(store_name: Any) -> None:
    with pytest.raises(ValueError, match="store_name must be a non-empty string"):
        FoundryAgentSessionStore(_platform_context(), store_name=store_name)
    with pytest.raises(ValueError, match="store_name must be a non-empty string"):
        AgentSessionStoreProvider(store_name=store_name)


async def test_get_agent_session_returns_deserialized_session() -> None:
    store = _store()
    session = AgentSession(session_id="agent-session-1")
    session.state["turn_count"] = 2
    store.get_item = AsyncMock(return_value=SimpleNamespace(value=session.to_dict(), etag="etag-1"))

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ) as get_or_create:
        result = await FoundryAgentSessionStore(_platform_context()).get("storage-session-1")

    assert result is not None
    assert result.to_dict() == session.to_dict()
    assert result is not session
    get_or_create.assert_awaited_once_with("agent_sessions", user_isolation=True)
    store.get_item.assert_awaited_once_with("storage-session-1", call_id="call-1")


async def test_get_missing_agent_session_returns_none() -> None:
    store = _store()
    store.get_item = AsyncMock(return_value=None)

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ):
        result = await FoundryAgentSessionStore(_platform_context()).get("missing")

    assert result is None


async def test_delete_agent_session_is_idempotent() -> None:
    store = _store()

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ):
        await FoundryAgentSessionStore(_platform_context()).delete("storage-session-1")

    store.delete_item.assert_awaited_once_with("storage-session-1", call_id="call-1")


async def test_deleted_hosted_agent_session_can_be_recreated_with_the_same_store() -> None:
    config = _config(is_hosted=True)
    context = _platform_context()
    sessions = AgentSessionStoreProvider().get_store(config=config, platform_context=context)
    first = AgentSession()
    first.state["turn"] = 1
    await sessions.set("conversation-1", first)
    assert await sessions.get("conversation-1") is not None
    await sessions.delete("conversation-1")

    replacement = AgentSession()
    replacement.state["turn"] = 2
    await sessions.set("conversation-1", replacement)

    current = await AgentSessionStoreProvider().get_store(config=config, platform_context=context).get("conversation-1")
    assert current is not None and current.state["turn"] == 2


@pytest.mark.parametrize("is_hosted", [True, False])
def test_agent_session_storage_provider_uses_foundry_store(is_hosted: bool) -> None:
    provider = AgentSessionStoreProvider()
    config = _config(is_hosted=is_hosted)
    platform_context = _platform_context()

    storage = provider.get_store(config=config, platform_context=platform_context)

    assert type(storage) is FoundryAgentSessionStore
    assert storage.platform_context is platform_context


def test_agent_session_storage_provider_creates_request_scoped_storage() -> None:
    with patch("agent_framework_foundry_hosting._shared.FoundryAgentSessionStore") as storage_type:
        provider = AgentSessionStoreProvider()
        config = _config(is_hosted=False)
        first_context = _platform_context("call-1")
        second_context = _platform_context("call-2")
        provider.get_store(config=config, platform_context=first_context)
        provider.get_store(config=config, platform_context=second_context)

    assert storage_type.call_args_list[0].args == (first_context,)
    assert storage_type.call_args_list[1].args == (second_context,)


async def test_agent_session_provider_reuses_hosted_store_client_across_requests(
    hosted_store_resources: tuple[MagicMock, MagicMock],
) -> None:
    store = _store()
    store.get_item = AsyncMock(return_value=None)
    store.aclose = AsyncMock()
    provider = AgentSessionStoreProvider()
    config = _config(is_hosted=False)
    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ) as get_or_create:
        for call_id in ("call-1", "call-2"):
            storage = provider.get_store(config=config, platform_context=_platform_context(call_id))
            assert await storage.get("session") is None
            await storage.set("session", AgentSession(session_id="session"))

        get_or_create.assert_awaited_once()
        assert get_or_create.await_args is not None
        assert get_or_create.await_args.args[0] == "agent_sessions"
        assert [call.kwargs["call_id"] for call in store.get_item.call_args_list] == ["call-1", "call-2"]
        store.__aenter__.assert_not_awaited()
        store.aclose.assert_not_awaited()

        await provider.aclose()
        store.aclose.assert_awaited_once()

        # After close, operations open and close their own store instead of recreating shared clients.
        storage = provider.get_store(config=config, platform_context=_platform_context("call-3"))
        assert await storage.get("session") is None

    assert get_or_create.await_count == 2
    assert get_or_create.await_args is not None
    assert get_or_create.await_args.args == ("agent_sessions",)
    store.__aenter__.assert_awaited_once()
    credential, session = hosted_store_resources
    credential.close.assert_awaited_once()
    session.close.assert_awaited_once()


async def test_agent_session_provider_opens_local_store_per_operation() -> None:
    store = _store()
    store.get_item = AsyncMock(return_value=None)
    provider = AgentSessionStoreProvider()
    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ) as get_or_create:
        storage = provider.get_store(config=_config(is_hosted=False), platform_context=_platform_context("call"))
        assert await storage.get("session") is None
        await storage.set("session", AgentSession(session_id="session"))

    assert get_or_create.await_count == 2
    assert store.__aenter__.await_count == 2


@pytest.mark.usefixtures("hosted_store_resources")
async def test_store_cache_resolves_concurrent_requests_once() -> None:
    store = _store()
    release = asyncio.Event()

    async def resolve(name: str, *args: Any, **kwargs: Any) -> Any:
        await release.wait()
        return store

    cache = _FoundryStateStoreCache()
    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create", new=AsyncMock(side_effect=resolve)
    ) as get_or_create:

        async def open_store() -> Any:
            async with cache.open_store("sessions") as opened:
                return opened

        waiters = [asyncio.create_task(open_store()) for _ in range(3)]
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.gather(*waiters) == [store, store, store]

    get_or_create.assert_awaited_once()


@pytest.mark.usefixtures("hosted_store_resources")
async def test_store_cache_retries_after_failed_resolution() -> None:
    store = _store()
    cache = _FoundryStateStoreCache()
    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(side_effect=[RuntimeError("metadata unavailable"), store]),
    ) as get_or_create:

        async def open_store() -> Any:
            async with cache.open_store("sessions") as opened:
                return opened

        with pytest.raises(RuntimeError, match="metadata unavailable"):
            await open_store()
        assert await open_store() is store
        assert await open_store() is store

    assert get_or_create.await_count == 2


@pytest.mark.usefixtures("hosted_store_resources")
async def test_store_cache_waiter_cancellation_keeps_shared_resolution() -> None:
    store = _store()
    release = asyncio.Event()

    async def resolve(name: str, *args: Any, **kwargs: Any) -> Any:
        await release.wait()
        return store

    cache = _FoundryStateStoreCache()
    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create", new=AsyncMock(side_effect=resolve)
    ) as get_or_create:

        async def open_store() -> Any:
            async with cache.open_store("sessions") as opened:
                return opened

        cancelled = asyncio.create_task(open_store())
        survivor = asyncio.create_task(open_store())
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        release.set()
        assert await survivor is store
        assert await open_store() is store

    get_or_create.assert_awaited_once()


@pytest.mark.usefixtures("hosted_store_resources")
async def test_store_cache_uses_operation_scoped_store_after_capacity() -> None:
    cache = _FoundryStateStoreCache(max_entries=2)
    stores = {name: _store() for name in ("a", "b", "c")}
    for store in stores.values():
        store.aclose = AsyncMock()

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(side_effect=lambda name, *args, **kwargs: stores[name]),
    ) as get_or_create:
        for name in ("a", "b", "a", "c", "b", "c"):
            async with cache.open_store(name):
                pass
        await cache.aclose()

    assert [call.args[0] for call in get_or_create.await_args_list] == ["a", "b", "c", "c"]
    assert stores["a"].aclose.await_count == 1
    assert stores["b"].aclose.await_count == 1
    assert stores["c"].__aenter__.await_count == 2
    assert stores["c"].__aexit__.await_count == 2


async def test_hosted_store_cache_shares_credential_and_connection_pool(
    hosted_store_resources: tuple[MagicMock, MagicMock],
) -> None:
    credential, session = hosted_store_resources
    stores = {"a": _store(), "b": _store()}
    for store in stores.values():
        store.aclose = AsyncMock()
    cache = _FoundryStateStoreCache()
    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(side_effect=lambda name, *args, **kwargs: stores[name]),
    ) as get_or_create:
        for name in ("a", "b"):
            async with cache.open_store(name):
                pass
        await cache.aclose()
        await cache.aclose()

    for call in get_or_create.await_args_list:
        assert call.args[1] is credential
        assert call.kwargs["user_isolation"] is True
        transport = call.kwargs["transport"]
        assert transport.session is session
        assert transport._session_owner is False  # pyright: ignore[reportPrivateUsage]
    for store in stores.values():
        store.aclose.assert_awaited_once()
    session.close.assert_awaited_once()
    credential.close.assert_awaited_once()
    assert not cache.active


@pytest.mark.usefixtures("hosted_store_resources")
async def test_store_cache_waits_for_active_store_operations_before_closing() -> None:
    store = _store()
    store.aclose = AsyncMock()
    cache = _FoundryStateStoreCache()
    started = asyncio.Event()
    release = asyncio.Event()

    async def use_store() -> None:
        async with cache.open_store("sessions") as opened:
            assert opened is store
            started.set()
            await release.wait()

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
        new=AsyncMock(return_value=store),
    ):
        operation = asyncio.create_task(use_store())
        await started.wait()
        closing = asyncio.create_task(cache.aclose())
        await asyncio.sleep(0)
        store.aclose.assert_not_awaited()

        release.set()
        await operation
        await closing

    store.aclose.assert_awaited_once()


@pytest.mark.usefixtures("hosted_store_resources")
async def test_store_cache_shutdown_cancels_pending_resolution() -> None:
    cache = _FoundryStateStoreCache()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def resolve(name: str, *args: Any, **kwargs: Any) -> Any:
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def use_store() -> None:
        async with cache.open_store("sessions"):
            pass

    with patch(
        "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create", new=AsyncMock(side_effect=resolve)
    ):
        operation = asyncio.create_task(use_store())
        await started.wait()
        await cache.aclose()
        with pytest.raises(asyncio.CancelledError):
            await operation

    assert cancelled.is_set()


def test_store_cache_rejects_cross_loop_use_and_close(
    hosted_store_resources: tuple[MagicMock, MagicMock],
) -> None:
    credential, session = hosted_store_resources
    store = _store()
    store.aclose = AsyncMock()
    cache = _FoundryStateStoreCache()
    first_loop = asyncio.new_event_loop()
    second_loop = asyncio.new_event_loop()

    async def use_store() -> Any:
        async with cache.open_store("sessions") as opened:
            return opened

    try:
        with patch(
            "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
            new=AsyncMock(return_value=store),
        ):
            assert first_loop.run_until_complete(use_store()) is store
            with pytest.raises(RuntimeError, match="event loop"):
                second_loop.run_until_complete(use_store())
            with pytest.raises(RuntimeError, match="event loop"):
                second_loop.run_until_complete(cache.aclose())

            assert not cache._closed  # pyright: ignore[reportPrivateUsage]
            assert len(cache._entries) == 1  # pyright: ignore[reportPrivateUsage]
            first_loop.run_until_complete(cache.aclose())

        store.aclose.assert_awaited_once()
        credential.close.assert_awaited_once()
        session.close.assert_awaited_once()
    finally:
        first_loop.close()
        second_loop.close()


@pytest.mark.parametrize("provider", ["agent", "checkpoint"])
@pytest.mark.parametrize(
    ("platform_session_id", "request_session_id", "user_id", "call_id"),
    [
        ("", "sandbox-1", "user", "call"),
        ("sandbox-1", "other-sandbox", "user", "call"),
        ("sandbox-1", "sandbox-1", None, "call"),
        ("sandbox-1", "sandbox-1", "user", None),
    ],
)
def test_hosted_store_providers_reject_missing_platform_identity(
    provider: str, platform_session_id: str, request_session_id: str, user_id: str | None, call_id: str | None
) -> None:
    context = FoundryAgentRequestContext(session_id=request_session_id, user_id=user_id, call_id=call_id)
    config = _config(is_hosted=True, session_id=platform_session_id)
    with pytest.raises(RuntimeError, match="FOUNDRY_AGENT_SESSION_ID|does not match|user ID and call ID"):
        if provider == "agent":
            AgentSessionStoreProvider().get_store(config=config, platform_context=context)
        else:
            CheckpointStoreProvider().get_store(config=config, context_id="workflow", platform_context=context)


async def test_hosted_store_names_partition_sandbox_and_forward_call_id() -> None:
    names: list[str] = []
    store = _store()

    async def get_store(name: str, *, user_isolation: bool) -> MagicMock:
        assert user_isolation is True
        names.append(name)
        return store

    contexts = [
        _platform_context(call_id="call-1", session_id="../sandbox/" * 100),
        _platform_context(call_id="call-2", session_id="other-sandbox"),
    ]

    with patch("agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create", new=get_store):
        for context in contexts:
            config = _config(is_hosted=True, session_id=context.session_id)
            sessions = AgentSessionStoreProvider().get_store(config=config, platform_context=context)
            await sessions.set("response-1", AgentSession())
            checkpoints = CheckpointStoreProvider().get_store(
                config=config, context_id="../../conversation", platform_context=context
            )
            await checkpoints.save(_checkpoint("checkpoint-1"))

    assert len(names) == len(set(names)) == 4
    assert all(name.split("/")[1] == "v2" and len(name) <= 128 for name in names)
    assert all("user-1" not in name and "sandbox" not in name and "conversation" not in name for name in names)
    assert {call.kwargs["call_id"] for call in store.create_item.await_args_list} == {"call-1", "call-2"}
    assert {call.kwargs["call_id"] for call in store.set_item.await_args_list} == {"call-1", "call-2"}


async def test_hosted_scope_does_not_read_existing_unscoped_agent_session() -> None:
    context = _platform_context()
    legacy = await FoundryStateStore.get_or_create("agent_sessions", user_isolation=True)
    session = AgentSession(session_id="legacy-session")
    session.state["turn_count"] = 1
    async with legacy:
        await legacy.create_item("response-1", session.to_dict(), call_id=context.call_id)

    scoped = AgentSessionStoreProvider().get_store(config=_config(is_hosted=True), platform_context=context)
    assert await scoped.get("response-1") is None
    assert await scoped.get("response-1") is None

    async with legacy:
        assert await legacy.get_item("response-1", call_id=context.call_id) is not None


async def test_hosted_scope_does_not_read_existing_unscoped_checkpoint() -> None:
    context = _platform_context()
    legacy_checkpoint = await FoundryStateStore.get_or_create("checkpoints/conversation-1", user_isolation=True)
    async with legacy_checkpoint:
        await legacy_checkpoint.create_item(
            "checkpoint-1", encode_checkpoint_value(_checkpoint("checkpoint-1").to_dict()), call_id=context.call_id
        )

    config = _config(is_hosted=True)
    checkpoints = CheckpointStoreProvider().get_store(
        config=config, context_id="conversation-1", platform_context=context
    )
    with pytest.raises(WorkflowCheckpointException, match="No checkpoint found"):
        await checkpoints.load("checkpoint-1")


async def test_hosted_session_and_checkpoint_data_stay_in_one_sandbox() -> None:
    config = _config(is_hosted=True)
    first_context = _platform_context(session_id="sandbox-1")
    second_context = _platform_context(session_id="sandbox-2")
    second_config = _config(is_hosted=True, session_id="sandbox-2")
    sessions = AgentSessionStoreProvider()
    checkpoints = CheckpointStoreProvider()

    first_session_store = sessions.get_store(config=config, platform_context=first_context)
    await first_session_store.set("response-1", AgentSession())
    second_session_store = sessions.get_store(config=second_config, platform_context=second_context)
    assert await second_session_store.get("response-1") is None
    continued_context = _platform_context(call_id="call-2", session_id="sandbox-1")
    continued_session_store = sessions.get_store(config=config, platform_context=continued_context)
    assert await continued_session_store.get("response-1") is not None

    first_checkpoint_store = checkpoints.get_store(
        config=config, context_id="conversation-1", platform_context=first_context
    )
    await first_checkpoint_store.save(_checkpoint("checkpoint-1"))
    continued_checkpoint_store = checkpoints.get_store(
        config=config, context_id="conversation-1", platform_context=continued_context
    )
    assert await continued_checkpoint_store.load("checkpoint-1") == _checkpoint("checkpoint-1")
    second_checkpoint_store = checkpoints.get_store(
        config=second_config, context_id="conversation-1", platform_context=second_context
    )
    with pytest.raises(WorkflowCheckpointException, match="No checkpoint found"):
        await second_checkpoint_store.load("checkpoint-1")


async def test_hosted_session_rejects_a_stale_etag_without_overwriting_the_winner() -> None:
    config = _config(is_hosted=True)
    provider = AgentSessionStoreProvider()
    first = provider.get_store(config=config, platform_context=_platform_context("call-1"))
    second = provider.get_store(config=config, platform_context=_platform_context("call-2"))

    assert await first.get("conversation-1") is None
    await first.set("conversation-1", AgentSession())
    first_session = await first.get("conversation-1")
    second_session = await second.get("conversation-1")
    assert first_session is not None and second_session is not None

    first_session.state["winner"] = True
    second_session.state["winner"] = False
    await first.set("conversation-1", first_session)
    with pytest.raises(AgentSessionConflictError, match="Another request advanced this agent session"):
        await second.set("conversation-1", second_session)

    current_store = provider.get_store(config=config, platform_context=_platform_context("call-3"))
    current = await current_store.get("conversation-1")
    assert current is not None and current.state["winner"] is True


async def test_concurrent_new_hosted_sessions_conflict_on_create() -> None:
    config = _config(is_hosted=True)
    provider = AgentSessionStoreProvider()
    first = provider.get_store(config=config, platform_context=_platform_context("call-1"))
    second = provider.get_store(config=config, platform_context=_platform_context("call-2"))
    assert await first.get("conversation-1") is None
    assert await second.get("conversation-1") is None

    await first.set("conversation-1", AgentSession())
    with pytest.raises(AgentSessionConflictError, match="Another request advanced this agent session"):
        await second.set("conversation-1", AgentSession())


async def test_hosted_previous_response_load_saves_a_new_key_without_predecessor_cas() -> None:
    config = _config(is_hosted=True)
    provider = AgentSessionStoreProvider()
    first = provider.get_store(config=config, platform_context=_platform_context("call-1"))
    initial_session = AgentSession()
    initial_session.state["turn_count"] = 1
    await first.set("response-1", initial_session)

    next_turn = provider.get_store(config=config, platform_context=_platform_context("call-2"))
    continued_session = await next_turn.get("response-1")
    assert continued_session is not None
    continued_session.state["turn_count"] = 2
    await next_turn.set("response-2", continued_session)

    previous = await provider.get_store(config=config, platform_context=_platform_context()).get("response-1")
    current = await provider.get_store(config=config, platform_context=_platform_context()).get("response-2")
    assert previous is not None and previous.state["turn_count"] == 1
    assert current is not None and current.state["turn_count"] == 2


async def test_loaded_session_without_an_etag_fails_closed() -> None:
    store = _store()
    store.get_item = AsyncMock(return_value=SimpleNamespace(value={}, etag=""))
    sessions = AgentSessionStoreProvider().get_store(
        config=_config(is_hosted=True), platform_context=_platform_context()
    )
    with (
        patch(
            "agent_framework_foundry_hosting._shared.FoundryStateStore.get_or_create",
            new=AsyncMock(return_value=store),
        ),
        pytest.raises(RuntimeError, match="without an ETag"),
    ):
        await sessions.get("conversation-1")
    store.set_item.assert_not_awaited()
