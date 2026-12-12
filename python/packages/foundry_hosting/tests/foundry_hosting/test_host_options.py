# Copyright (c) Microsoft. All rights reserved.

"""Verify explicit framework settings and the unvalidated AgentServer constructor boundary."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Mapping
from functools import partial
from types import MappingProxyType
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from agent_framework import Workflow
from azure.ai.agentserver.core import (
    AgentConfig,
    FoundryAgentRequestContext,
    reset_request_context,
    set_request_context,
)
from azure.ai.agentserver.responses import ResponseContext, ResponsesServerOptions
from azure.ai.agentserver.responses.models import CreateResponse, ResponseStreamEvent
from starlette.responses import JSONResponse

from agent_framework_foundry_hosting import (
    AgentSessionConflictError,
    InvalidHostedRequest,
    InvocationsHostServer,
    InvocationsWorkflowHostServer,
    ResponsesHostServer,
    ResponsesWorkflowHostServer,
    WorkflowTurn,
)
from agent_framework_foundry_hosting._agents_shared import resolve_agent
from agent_framework_foundry_hosting._workflows_shared import WorkflowConflictError

from .workflow_continuation_helpers import (  # pyrefly: ignore[missing-import] - pytest's importlib namespace  # pyrefly: ignore[missing-import] - pytest's importlib namespace  # pyrefly: ignore[missing-import] - pytest's importlib namespace
    ACCEPTED_FACTORY_FORMS,
    FAILING_TEXT,
    REJECTED_FACTORIES,
    MinimalAgent,
    build_host,
    build_minimal_workflow,
    failed_turn,
    gated_host,
    is_responses_host,
    is_workflow_host,
    make_factory,
    post_and_disconnect,
    post_turn,
    response_failure,
)


def _construct_with_factory(host_type: type[Any], factory: Any) -> Any:
    if "Workflow" in host_type.__name__:
        return host_type(factory, parse_input=lambda request: WorkflowTurn(input="x"))
    return host_type(factory)


@pytest.mark.parametrize("form", ACCEPTED_FACTORY_FORMS)
async def test_every_host_passes_the_request_to_each_accepted_factory_form(host_type: type[Any], form: str) -> None:
    received: list[object] = []
    request = object()
    if "Workflow" in host_type.__name__:
        host = _construct_with_factory(host_type, make_factory(form, build_minimal_workflow, received))
        built = await host._workflow_resolver.resolve(request)  # pyright: ignore[reportPrivateUsage]
        assert isinstance(built, Workflow)
    else:
        host = _construct_with_factory(host_type, make_factory(form, MinimalAgent, received))
        built = await resolve_agent(host._agent_source, request)  # pyright: ignore[reportPrivateUsage]
        assert isinstance(built, MinimalAgent)
    assert received == [request]


@pytest.mark.parametrize("form", sorted(REJECTED_FACTORIES))
def test_every_host_rejects_a_factory_that_cannot_receive_the_request(host_type: type[Any], form: str) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises(TypeError, match="factory must accept the request"),
    ):
        _construct_with_factory(host_type, REJECTED_FACTORIES[form])
    initialize.assert_not_called()


@pytest.mark.parametrize("host_type", ["ResponsesHostServer"], indirect=True)
def test_removed_approval_store_keyword_fails_before_sdk_construction(
    host_type: type[Any], host_constructor: partial[Any]
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises(TypeError, match="function_approval_store_provider"),
    ):
        host_constructor(function_approval_store_provider=None)
    initialize.assert_not_called()


@pytest.mark.parametrize(
    "settings",
    [
        None,
        {},
        MappingProxyType({}),
        {"default_model": "sdk-owned", "custom_sdk_setting": {"value": object()}},
        MappingProxyType({"steerable_conversations": True, "custom_sdk_setting": object()}),
    ],
)
def test_agent_server_kwargs_are_forwarded_without_validation_or_mutation(
    host_type: type[Any], host_constructor: partial[Any], settings: Mapping[str, Any] | None
) -> None:
    before = dict(settings or {})
    sdk_host = host_type.__bases__[0]
    with (
        patch.object(sdk_host, "__init__", side_effect=RuntimeError("SDK construction failed")) as initialize,
        pytest.raises(RuntimeError, match="SDK construction failed"),
    ):
        host_constructor(agent_server_kwargs=settings)
    initialize.assert_called_once()
    forwarded = initialize.call_args.kwargs
    assert "agent_server_kwargs" not in forwarded
    for key, value in before.items():
        assert forwarded[key] is value
    assert dict(settings or {}) == before


@pytest.mark.parametrize("log_level", [None, "DEBUG"])
def test_log_level_is_forwarded_unchanged_to_agent_server(
    host_type: type[Any], host_constructor: partial[Any], log_level: str | None
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__", side_effect=RuntimeError("SDK boundary")) as initialize,
        pytest.raises(RuntimeError, match="SDK boundary"),
    ):
        host_constructor(log_level=log_level)
    assert initialize.call_args.kwargs["log_level"] == log_level


@pytest.mark.parametrize("interval", [True, 1.5, "5", 0, -1])
def test_invalid_explicit_heartbeats_fail_before_sdk_construction(
    host_type: type[Any], host_constructor: partial[Any], interval: Any
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises((TypeError, ValueError), match="sse_keep_alive_interval_seconds"),
    ):
        host_constructor(sse_keep_alive_interval_seconds=interval)
    initialize.assert_not_called()


@pytest.mark.parametrize("host_type", ["ResponsesHostServer", "ResponsesWorkflowHostServer"], indirect=True)
@pytest.mark.parametrize(
    "settings",
    [
        {"shutdown_grace_period_seconds": True},
        {"shutdown_grace_period_seconds": 0},
        {"shutdown_grace_period_seconds": -1},
        {"background_recovery": None},
        {"background_recovery": 1},
    ],
)
def test_invalid_responses_settings_fail_before_sdk_construction(
    host_type: type[Any], host_constructor: partial[Any], settings: dict[str, Any]
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises((TypeError, ValueError), match=next(iter(settings))),
    ):
        host_constructor(**settings)
    initialize.assert_not_called()


@pytest.mark.parametrize("host_type", ["ResponsesHostServer", "ResponsesWorkflowHostServer"], indirect=True)
def test_removed_resilient_background_host_setting_is_rejected(
    host_type: type[Any], host_constructor: partial[Any]
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises(TypeError, match="resilient_background"),
    ):
        host_constructor(resilient_background=True)
    initialize.assert_not_called()


@pytest.mark.parametrize("host_type", ["ResponsesHostServer"], indirect=True)
@pytest.mark.parametrize("limit", [None, 3])
def test_history_limit_inherits_sdk_default_or_sets_an_explicit_cap(
    host_type: type[Any], host_constructor: partial[Any], monkeypatch: pytest.MonkeyPatch, limit: int | None
) -> None:
    monkeypatch.setenv("DEFAULT_FETCH_HISTORY_ITEM_COUNT", "7")
    with (
        patch.object(host_type.__bases__[0], "__init__", side_effect=RuntimeError("SDK boundary")) as initialize,
        pytest.raises(RuntimeError, match="SDK boundary"),
    ):
        host_constructor(max_history_items=limit)
    options = initialize.call_args.kwargs["options"]
    expected = ResponsesServerOptions().default_fetch_history_count if limit is None else limit
    assert options.default_fetch_history_count == expected
    assert options.default_model is None
    assert options.steerable_conversations is False


@pytest.mark.parametrize("host_type", ["ResponsesHostServer", "ResponsesWorkflowHostServer"], indirect=True)
def test_response_operational_settings_reach_the_sdk(host_type: type[Any], host_constructor: partial[Any]) -> None:
    settings: dict[str, Any] = {
        "sse_keep_alive_interval_seconds": 3,
        "shutdown_grace_period_seconds": 2,
        "background_recovery": True,
    }
    if host_type.__name__ == "ResponsesHostServer":
        settings.update(history_source="inference_service", background_source="inference_service")
    with (
        patch.object(host_type.__bases__[0], "__init__", side_effect=RuntimeError("SDK boundary")) as initialize,
        pytest.raises(RuntimeError, match="SDK boundary"),
    ):
        host_constructor(**settings)
    options = initialize.call_args.kwargs["options"]
    assert options.sse_keep_alive_interval_seconds == 3
    assert options.shutdown_grace_period_seconds == 2
    assert options.resilient_background is True


@pytest.mark.parametrize("host_type", ["InvocationsHostServer", "InvocationsWorkflowHostServer"], indirect=True)
@pytest.mark.parametrize("environment, explicit", [(None, None), ("0", None), ("3", None), ("3", 5)])
def test_invocations_heartbeat_configuration_is_per_host(
    host_constructor: partial[Any],
    monkeypatch: pytest.MonkeyPatch,
    environment: str | None,
    explicit: int | None,
) -> None:
    if environment is None:
        monkeypatch.delenv("SSE_KEEPALIVE_INTERVAL", raising=False)
    else:
        monkeypatch.setenv("SSE_KEEPALIVE_INTERVAL", environment)
    inherited_interval = AgentConfig.from_env().sse_keepalive_interval
    if environment is not None:
        assert inherited_interval == int(environment)
    configured = host_constructor(sse_keep_alive_interval_seconds=explicit)
    inherited = host_constructor()
    assert configured.config.sse_keepalive_interval == (explicit if explicit is not None else inherited_interval)
    assert inherited.config.sse_keepalive_interval == inherited_interval
    assert configured.config is not inherited.config


@pytest.mark.parametrize("host_type", ["ResponsesHostServer"], indirect=True)
@pytest.mark.parametrize(
    "settings",
    [
        {"max_history_items": True},
        {"max_history_items": 1.5},
        {"max_history_items": 0},
        {"max_history_items": -1},
        {"max_history_items": 3, "history_source": "agent_managed"},
        {"max_history_items": 3, "history_source": "inference_service"},
        {"background_recovery": True},
    ],
)
def test_agent_setting_applicability_fails_before_sdk_construction(
    host_type: type[Any], host_constructor: partial[Any], settings: dict[str, Any]
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises((TypeError, ValueError), match=next(iter(settings))),
    ):
        host_constructor(**settings)
    initialize.assert_not_called()


async def test_shutdown_handlers_chain_after_on_shutdown_on_every_host(
    host_type: type[Any], host_constructor: partial[Any]
) -> None:
    calls: list[str] = []
    host = host_constructor(on_shutdown=lambda: calls.append("on_shutdown"))

    async def first() -> None:
        calls.append("first")

    async def second() -> None:
        calls.append("second")

    host.shutdown_handler(first)
    host.shutdown_handler(second)
    await host._dispatch_shutdown()  # pyright: ignore[reportPrivateUsage]

    assert calls == ["on_shutdown", "first", "second"]


@pytest.mark.parametrize("host_type", ["InvocationsHostServer", "InvocationsWorkflowHostServer"], indirect=True)
@pytest.mark.parametrize("wait", [None, 7])
def test_invocations_shutdown_wait_reaches_the_sdk_only_when_supplied(
    host_type: type[Any], host_constructor: partial[Any], wait: int | None
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__", side_effect=RuntimeError("SDK boundary")) as initialize,
        pytest.raises(RuntimeError, match="SDK boundary"),
    ):
        host_constructor(shutdown_grace_period_seconds=wait)
    forwarded = initialize.call_args.kwargs
    if wait is None:
        assert "graceful_shutdown_timeout" not in forwarded
    else:
        assert forwarded["graceful_shutdown_timeout"] == wait
        # The installed SDK accepts the keyword.
        host_constructor(shutdown_grace_period_seconds=wait)


@pytest.mark.parametrize("host_type", ["InvocationsHostServer", "InvocationsWorkflowHostServer"], indirect=True)
@pytest.mark.parametrize(
    "settings",
    [
        {"shutdown_grace_period_seconds": True},
        {"shutdown_grace_period_seconds": 1.5},
        {"shutdown_grace_period_seconds": 0},
        {"shutdown_grace_period_seconds": -1},
        {"on_shutdown": "not callable"},
    ],
)
def test_invalid_invocations_shutdown_settings_fail_before_sdk_construction(
    host_type: type[Any], host_constructor: partial[Any], settings: dict[str, Any]
) -> None:
    with (
        patch.object(host_type.__bases__[0], "__init__") as initialize,
        pytest.raises((TypeError, ValueError), match=next(iter(settings))),
    ):
        host_constructor(**settings)
    initialize.assert_not_called()


@pytest.mark.parametrize("host_type", ["InvocationsHostServer", "InvocationsWorkflowHostServer"], indirect=True)
def test_invocations_shutdown_wait_collides_with_the_same_sdk_keyword(host_constructor: partial[Any]) -> None:
    with pytest.raises(TypeError, match="graceful_shutdown_timeout"):
        host_constructor(shutdown_grace_period_seconds=5, agent_server_kwargs={"graceful_shutdown_timeout": 9})


WORKFLOW_HOSTS = [ResponsesWorkflowHostServer, InvocationsWorkflowHostServer]


@pytest.mark.parametrize("workflow_host", WORKFLOW_HOSTS)
@pytest.mark.parametrize("value", [1, "true", None])
def test_workflow_hosts_reject_a_reclaim_setting_that_is_not_a_boolean(workflow_host: type[Any], value: Any) -> None:
    with (
        patch.object(workflow_host.__bases__[0], "__init__") as initialize,
        pytest.raises(TypeError, match="reclaim_superseded_state must be a boolean"),
    ):
        build_host(workflow_host, reclaim_superseded_state=value)
    initialize.assert_not_called()


@pytest.mark.parametrize("workflow_host", WORKFLOW_HOSTS)
def test_workflow_hosts_keep_superseded_state_by_default(workflow_host: type[Any]) -> None:
    assert build_host(workflow_host)._reclaim_superseded_state is False  # pyright: ignore[reportPrivateUsage]
    reclaiming = build_host(workflow_host, reclaim_superseded_state=True)
    assert reclaiming._reclaim_superseded_state is True  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("workflow_host", WORKFLOW_HOSTS)
@pytest.mark.parametrize(
    ("value", "error"),
    [(0, ValueError), (-1, ValueError), (True, TypeError), ("4096", TypeError), (1.5, TypeError), (None, TypeError)],
)
def test_workflow_hosts_reject_an_invalid_stored_output_limit(
    workflow_host: type[Any], value: Any, error: type[Exception]
) -> None:
    with (
        patch.object(workflow_host.__bases__[0], "__init__") as initialize,
        pytest.raises(error, match="max_stored_output_bytes"),
    ):
        build_host(workflow_host, max_stored_output_bytes=value)
    initialize.assert_not_called()


RESPONSES_HOSTS = [ResponsesHostServer, ResponsesWorkflowHostServer]
OPENAI_CONVERSATION_LOCKED = {
    "error": {
        "message": "Another process is currently operating on this conversation. Please retry in a few seconds.",
        "type": "invalid_request_error",
        "param": "conversation",
        "code": "conversation_locked",
    }
}
SESSION_LOCKED = {
    "error": {
        "message": "Another request is currently operating on this session. Please retry in a few seconds.",
        "code": "conversation_locked",
        "status": 400,
    }
}


def _completed(host_type: type[Any], response: Any) -> bool:
    if response.status_code != 200:
        return False
    return response.json()["status"] == "completed" if is_responses_host(host_type) else "error" not in response.json()


@pytest.mark.parametrize("stream", [False, True])
async def test_every_host_rejects_a_second_request_for_a_busy_key_at_once(host_type: type[Any], stream: bool) -> None:
    gate = asyncio.Event()
    host, started, runs = gated_host(host_type, gate)
    # A Responses request is checked when it names a conversation. An Invocations request always has a session.
    continuation: dict[str, Any] = {"conversation": "conv_busy"} if is_responses_host(host_type) else {}
    first = asyncio.create_task(post_turn(host, "first", session="busy", **continuation))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)

        second = await asyncio.wait_for(
            post_turn(host, "second", session="busy", stream=stream, **continuation), timeout=5
        )

        # HTTP 400 before any response or stream exists, for a JSON and for a streaming request.
        assert second.status_code == 400
        assert second.json() == (OPENAI_CONVERSATION_LOCKED if is_responses_host(host_type) else SESSION_LOCKED)
        assert runs == ["first"]

        gate.set()
        assert _completed(host_type, await asyncio.wait_for(first, timeout=5))
        # The key is free again, so the caller can send the rejected request again.
        assert _completed(host_type, await post_turn(host, "second", session="busy", **continuation))
        assert runs == ["first", "second"]
    finally:
        gate.set()
        if not first.done():
            first.cancel()
        await asyncio.gather(first, return_exceptions=True)


async def test_every_host_frees_the_key_after_a_failed_turn(host_type: type[Any]) -> None:
    host, _, runs = gated_host(host_type, asyncio.Event())
    continuation: dict[str, Any] = {"conversation": "conv_failed"} if is_responses_host(host_type) else {}

    failed = await post_turn(host, FAILING_TEXT, session="failed", **continuation)

    assert not _completed(host_type, failed)
    assert len(host._running_turns) == 0  # pyright: ignore[reportPrivateUsage]
    # A failed turn blocks a workflow lineage, but it never leaves the key busy.
    following = await post_turn(host, "second", session="failed", **continuation)
    assert following.status_code != 400
    if not is_workflow_host(host_type):
        assert _completed(host_type, following)
        assert runs == [FAILING_TEXT, "second"]


@pytest.mark.parametrize("moment", ["before the turn runs", "while the turn runs"])
async def test_every_host_frees_the_key_when_a_streaming_caller_disconnects(host_type: type[Any], moment: str) -> None:
    gate = asyncio.Event()
    host, started, _ = gated_host(host_type, gate)
    continuation: dict[str, Any] = {"conversation": "conv_gone"} if is_responses_host(host_type) else {}
    disconnect = started
    if moment == "before the turn runs":
        disconnect = asyncio.Event()
        disconnect.set()

    await asyncio.wait_for(post_and_disconnect(host, "first", disconnect, session="gone", **continuation), timeout=5)

    # The interrupted turn ends in the server's own task, shortly after the disconnect.
    for _ in range(100):
        if len(host._running_turns) == 0:  # pyright: ignore[reportPrivateUsage]
            break
        await asyncio.sleep(0.01)
    assert len(host._running_turns) == 0  # pyright: ignore[reportPrivateUsage]
    # The interrupted turn can block a workflow lineage, but the key is not busy.
    following = await post_turn(host, "second", session="gone", **continuation)
    assert following.status_code != 400


@pytest.mark.parametrize("responses_host", RESPONSES_HOSTS)
async def test_responses_requests_that_name_no_conversation_are_not_checked(responses_host: type[Any]) -> None:
    gate = asyncio.Event()
    host, started, runs = gated_host(responses_host, gate)
    first = asyncio.create_task(post_turn(host, "first"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)

        second = await asyncio.wait_for(post_turn(host, "second"), timeout=5)

        assert _completed(responses_host, second)
        assert runs == ["first", "second"]
    finally:
        gate.set()
        await asyncio.wait_for(first, timeout=5)


async def test_two_requests_from_one_previous_response_are_a_legal_fork_on_the_agent_host() -> None:
    gate = asyncio.Event()
    host, started, runs = gated_host(ResponsesHostServer, gate)
    parent = (await post_turn(host, "parent")).json()
    assert parent["status"] == "completed"
    first = asyncio.create_task(post_turn(host, "first", previous_response_id=parent["id"]))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)

        second = await asyncio.wait_for(post_turn(host, "second", previous_response_id=parent["id"]), timeout=5)

        assert second.status_code == 200 and second.json()["status"] == "completed"
        assert runs == ["parent", "first", "second"]
    finally:
        gate.set()
        assert (await asyncio.wait_for(first, timeout=5)).json()["status"] == "completed"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("responses_host", RESPONSES_HOSTS)
async def test_request_that_passed_the_route_check_while_busy_fails_before_it_runs(
    responses_host: type[Any], stream: bool
) -> None:
    gate = asyncio.Event()
    host, started, runs = gated_host(responses_host, gate)
    first = asyncio.create_task(post_turn(host, "first", conversation="conv_race"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        # Two requests can pass the route check at the same instant; the handler of the second then finds the key.
        module = responses_host.__module__
        with patch(f"{module}._busy_conversation_rejection", new=AsyncMock(return_value=None)):
            second = await asyncio.wait_for(
                post_turn(host, "second", stream=stream, conversation="conv_race"), timeout=5
            )

        if responses_host is ResponsesHostServer:
            assert second.status_code == 400
            assert second.json() == OPENAI_CONVERSATION_LOCKED
        else:
            failure = response_failure(second)
            assert (failure.http_status, failure.code) == (200, "conversation_locked")
            assert failure.message == OPENAI_CONVERSATION_LOCKED["error"]["message"]
        assert runs == ["first"]
    finally:
        gate.set()
        assert _completed(responses_host, await asyncio.wait_for(first, timeout=5))


async def test_responses_agent_reserves_named_conversation_before_sdk_history_prefetch() -> None:
    agent_gate = asyncio.Event()
    prefetch_gate = asyncio.Event()
    prefetch_started = asyncio.Event()
    host, started, runs = gated_host(ResponsesHostServer, agent_gate)
    endpoint = host._endpoint  # pyright: ignore[reportPrivateUsage]
    original_prefetch = endpoint._prefetch_history_ids  # pyright: ignore[reportPrivateUsage]
    prefetch_calls = 0

    async def gated_prefetch(ctx: Any, *, span: Any, agent_session_id: str | None) -> Any:
        nonlocal prefetch_calls
        prefetch_calls += 1
        if prefetch_calls == 1:
            prefetch_started.set()
            await prefetch_gate.wait()
        return await original_prefetch(ctx, span=span, agent_session_id=agent_session_id)

    first = asyncio.create_task(post_turn(host, "first", conversation="conv_prefetch_race"))
    try:
        with (
            patch(
                f"{ResponsesHostServer.__module__}._busy_conversation_rejection",
                new=AsyncMock(return_value=None),
            ),
            patch.object(endpoint, "_prefetch_history_ids", side_effect=gated_prefetch),  # pyright: ignore[reportPrivateUsage]
        ):
            await asyncio.wait_for(prefetch_started.wait(), timeout=5)
            second = await asyncio.wait_for(post_turn(host, "second", conversation="conv_prefetch_race"), timeout=5)

        assert second.status_code == 400
        assert second.json() == OPENAI_CONVERSATION_LOCKED
        assert prefetch_calls == 1
        assert runs == []

        prefetch_gate.set()
        await asyncio.wait_for(started.wait(), timeout=5)
        agent_gate.set()
        assert _completed(ResponsesHostServer, await asyncio.wait_for(first, timeout=5))
    finally:
        prefetch_gate.set()
        agent_gate.set()
        if not first.done():
            first.cancel()
        await asyncio.gather(first, return_exceptions=True)


async def test_responses_agent_releases_unclaimed_reservation_after_sdk_prefetch_failure() -> None:
    host, _, runs = gated_host(ResponsesHostServer, asyncio.Event())
    endpoint = host._endpoint  # pyright: ignore[reportPrivateUsage]

    async def fail_prefetch(ctx: Any, *, span: Any, agent_session_id: str | None) -> JSONResponse:
        return JSONResponse({"error": "history unavailable"}, status_code=503)

    with patch.object(
        endpoint,
        "_prefetch_history_ids",
        side_effect=fail_prefetch,  # pyright: ignore[reportPrivateUsage]
    ):
        failed = await post_turn(host, "first", conversation="conv_prefetch_failure")

    assert failed.status_code == 503
    assert len(host._running_turns) == 0  # pyright: ignore[reportPrivateUsage]
    assert _completed(
        ResponsesHostServer,
        await post_turn(host, "second", conversation="conv_prefetch_failure"),
    )
    assert runs == ["second"]


async def test_responses_agent_keeps_reservation_until_sdk_finishes_sending_response() -> None:
    host, _, runs = gated_host(ResponsesHostServer, asyncio.Event(), held_text="not-held")
    response_body_ready = asyncio.Event()
    allow_response_to_finish = asyncio.Event()

    async def hold_response_body(scope: Any, receive: Any, send: Any) -> None:
        async def gated_send(message: Any) -> None:
            if message["type"] == "http.response.body":
                response_body_ready.set()
                await allow_response_to_finish.wait()
            await send(message)

        await host(scope, receive, gated_send)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=hold_response_body), base_url="http://test"
    ) as client:
        first = asyncio.create_task(
            client.post(
                "/responses",
                params={"agent_session_id": "session"},
                headers={"x-agent-user-id": "user", "x-agent-foundry-call-id": "call-first"},
                json={"input": "first", "stream": False, "conversation": "conv_send"},
            )
        )
        try:
            await asyncio.wait_for(response_body_ready.wait(), timeout=5)
            assert runs == ["first"]
            assert host._running_turns.is_busy(("user", "conv_send"))  # pyright: ignore[reportPrivateUsage]

            second = await post_turn(host, "second", conversation="conv_send")
            assert second.status_code == 400
            assert second.json() == OPENAI_CONVERSATION_LOCKED
        finally:
            allow_response_to_finish.set()
            await asyncio.gather(first, return_exceptions=True)

    assert first.result().status_code == 200
    assert len(host._running_turns) == 0  # pyright: ignore[reportPrivateUsage]


async def test_responses_agent_background_turn_owns_reservation_until_turn_finishes() -> None:
    gate = asyncio.Event()
    host, started, runs = gated_host(ResponsesHostServer, gate)

    created = await post_turn(host, "first", conversation="conv_background", background=True)
    assert created.status_code == 200
    await asyncio.wait_for(started.wait(), timeout=5)
    assert host._running_turns.is_busy(("user", "conv_background"))  # pyright: ignore[reportPrivateUsage]

    second = await post_turn(host, "second", conversation="conv_background")
    assert second.status_code == 400
    assert second.json() == OPENAI_CONVERSATION_LOCKED
    assert runs == ["first"]

    gate.set()
    for _ in range(100):
        if len(host._running_turns) == 0:  # pyright: ignore[reportPrivateUsage]
            break
        await asyncio.sleep(0.01)
    assert len(host._running_turns) == 0  # pyright: ignore[reportPrivateUsage]


async def test_recovered_workflow_response_is_not_rejected_for_a_busy_conversation() -> None:
    gate = asyncio.Event()
    host: ResponsesWorkflowHostServer
    host, _, _ = gated_host(ResponsesWorkflowHostServer, gate)
    slot = host._running_turns.start(("user", "conv_recovered"))  # pyright: ignore[reportPrivateUsage]
    assert slot is not None
    context = ResponseContext(response_id="recovered", conversation_id="conv_recovered", mode_flags=MagicMock())
    context.is_recovery = True
    token = set_request_context(FoundryAgentRequestContext(session_id="session", user_id="user", call_id="call"))
    try:
        handle_response = cast(Callable[..., AsyncIterator[Any]], host._handle_response)
        events = [
            event
            async for event in handle_response(
                cast(CreateResponse, {"input": "first", "store": True, "background": True}),
                context,
                asyncio.Event(),
            )
        ]
    finally:
        reset_request_context(token)

    # A recovered response is the turn that was running. It reaches the workflow's own recovery checks.
    last_event = cast(ResponseStreamEvent, events[-1])
    assert last_event["type"] == "response.failed"
    response = last_event["response"]
    assert response is not None
    error = response["error"]
    assert error is not None
    assert error["code"] != "conversation_locked"
    # The slot of the turn that holds the key is not released by the recovered turn.
    assert host._running_turns.is_busy(("user", "conv_recovered"))  # pyright: ignore[reportPrivateUsage]


SECRET = "library detail that the caller must not see"


def _factory_runs_in_the_stream(host_type: type[Any], stream: bool) -> bool:
    """Whether a factory failure of this Invocations host is an SSE ``error`` event and not a JSON error.

    The agent host calls the parser, which selects the transport, before the factory. The workflow host
    calls the factory first, so its factory failure is always a JSON error.
    """
    return stream and not is_workflow_host(host_type)


@pytest.mark.parametrize("stream", [False, True])
async def test_every_host_reports_input_that_the_parser_rejects_with_its_reason(
    host_type: type[Any], stream: bool
) -> None:
    def parse(request: Any) -> Any:
        raise InvalidHostedRequest("The ticket ID is missing.")

    failure = await failed_turn(build_host(host_type, parse_input=parse), stream=stream)

    assert failure.message == "The ticket ID is missing."
    if is_responses_host(host_type):
        assert (failure.http_status, failure.code) == (200, "invalid_prompt")
    else:
        # The parser decides the transport, so a rejected request is always a JSON error.
        assert (failure.http_status, failure.code, failure.status) == (400, "invalid_request", 400)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("error_type", [ValueError, TypeError, KeyError, RuntimeError])
async def test_every_host_hides_an_exception_that_the_parser_raises(
    host_type: type[Any], error_type: type[Exception], stream: bool
) -> None:
    def parse(request: Any) -> Any:
        raise error_type(SECRET)

    failure = await failed_turn(build_host(host_type, parse_input=parse), stream=stream)

    assert SECRET not in failure.text
    if is_responses_host(host_type):
        assert (failure.http_status, failure.code) == (200, "server_error")
    else:
        assert (failure.http_status, failure.code, failure.status) == (500, "request_preparation_failed", 500)
        assert failure.message == "Failed to prepare invocation request."


@pytest.mark.parametrize("stream", [False, True])
async def test_every_host_reports_a_parser_result_of_the_wrong_type_as_a_host_error(
    host_type: type[Any], stream: bool
) -> None:
    failure = await failed_turn(build_host(host_type, parse_input=lambda request: {"input": "x"}), stream=stream)

    expected = "WorkflowTurn" if is_workflow_host(host_type) else "ParsedHostedAgentRequest"
    assert failure.message == f"parse_input must return {expected}."
    if is_responses_host(host_type):
        assert (failure.http_status, failure.code) == (200, "server_error")
    else:
        assert (failure.http_status, failure.code, failure.status) == (500, "request_preparation_failed", 500)


@pytest.mark.parametrize("stream", [False, True])
async def test_every_host_reports_a_request_that_the_factory_rejects_with_its_reason(
    host_type: type[Any], stream: bool
) -> None:
    def create(request: Any) -> Any:
        raise InvalidHostedRequest("This tenant has no agent.")

    failure = await failed_turn(build_host(host_type, source=create), stream=stream)

    assert failure.message == "This tenant has no agent."
    if is_responses_host(host_type):
        assert (failure.http_status, failure.code) == (200, "invalid_prompt")
    else:
        assert (failure.code, failure.status) == ("invalid_request", 400)
        assert failure.http_status == (200 if _factory_runs_in_the_stream(host_type, stream) else 400)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("error_type", [ValueError, WorkflowConflictError, AgentSessionConflictError])
async def test_every_host_hides_an_exception_that_the_factory_raises(
    host_type: type[Any], error_type: type[Exception], stream: bool
) -> None:
    def create(request: Any) -> Any:
        # A developer exception of a type that the host also uses must not select a caller-visible code.
        raise error_type(SECRET)

    failure = await failed_turn(build_host(host_type, source=create), stream=stream)

    assert SECRET not in failure.text
    if is_responses_host(host_type):
        assert (failure.http_status, failure.code) == (200, "server_error")
    else:
        assert (failure.code, failure.status) == ("request_preparation_failed", 500)
        assert failure.http_status == (200 if _factory_runs_in_the_stream(host_type, stream) else 500)
        assert failure.message == "Failed to prepare invocation request."


@pytest.mark.parametrize(
    ("invocations_host", "custom_parser"),
    [
        (InvocationsHostServer, False),
        (InvocationsHostServer, True),
        # A workflow host has no default parser.
        (InvocationsWorkflowHostServer, True),
    ],
)
async def test_invocations_hosts_report_a_body_that_is_not_json(
    invocations_host: type[Any], custom_parser: bool
) -> None:
    async def parse(request: Any) -> Any:
        # A developer parser reads the raw body itself; its decoding error is the caller's malformed body.
        return json.loads(await request.body())

    host = build_host(invocations_host, parse_input=parse if custom_parser else None)
    failure = await failed_turn(host, content=b'{"messages": "hello", ')

    assert (failure.http_status, failure.code, failure.status) == (400, "invalid_request", 400)
    assert failure.message == "The request body is not valid JSON."


@pytest.mark.parametrize("stream", [False, True])
async def test_successful_turn_has_no_error_member(host_type: type[Any], stream: bool) -> None:
    # The control for every failure test in this module: the same host and request succeed without the fault.
    response = await post_turn(build_host(host_type), stream=stream)

    assert response.status_code == 200
    if stream:
        assert "event: error" not in response.text
        assert "response.failed" not in response.text
    else:
        assert not response.json().get("error")
