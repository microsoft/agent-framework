# Copyright (c) Microsoft. All rights reserved.

"""Verify that each host runs one turn at a time for a session or a named conversation in one process.

A second request for a busy key is rejected at once with ``conversation_locked``, as the OpenAI service does.
It does not wait, and it does not run the agent or the workflow.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from azure.ai.agentserver.core import FoundryAgentRequestContext, reset_request_context, set_request_context
from azure.ai.agentserver.responses import CreateResponse, ResponseContext

from agent_framework_foundry_hosting import ResponsesHostServer, ResponsesWorkflowHostServer

from .host_consistency_helpers import (  # pyrefly: ignore[missing-import] - pytest's importlib namespace
    FAILING_TEXT,
    gated_host,
    is_responses_host,
    is_workflow_host,
    post_and_disconnect,
    post_turn,
    response_failure,
)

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
    continuation = {"conversation": "conv_busy"} if is_responses_host(host_type) else {}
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
    continuation = {"conversation": "conv_failed"} if is_responses_host(host_type) else {}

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
    continuation = {"conversation": "conv_gone"} if is_responses_host(host_type) else {}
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

        failure = response_failure(second)
        assert (failure.http_status, failure.code) == (200, "conversation_locked")
        assert failure.message == OPENAI_CONVERSATION_LOCKED["error"]["message"]
        assert runs == ["first"]
    finally:
        gate.set()
        assert _completed(responses_host, await asyncio.wait_for(first, timeout=5))


async def test_recovered_workflow_response_is_not_rejected_for_a_busy_conversation() -> None:
    gate = asyncio.Event()
    host, _, _ = gated_host(ResponsesWorkflowHostServer, gate)
    slot = host._running_turns.start(("user", "conv_recovered"))  # pyright: ignore[reportPrivateUsage]
    assert slot is not None
    context = ResponseContext(response_id="recovered", conversation_id="conv_recovered", mode_flags=MagicMock())
    context.is_recovery = True
    token = set_request_context(FoundryAgentRequestContext(session_id="session", user_id="user", call_id="call"))
    try:
        events = [
            event
            async for event in host._handle_response(  # pyright: ignore[reportPrivateUsage]
                CreateResponse(input="first", store=True, background=True), context, asyncio.Event()
            )
        ]
    finally:
        reset_request_context(token)

    # A recovered response is the turn that was running. It reaches the workflow's own recovery checks.
    assert events[-1]["type"] == "response.failed"
    assert events[-1]["response"]["error"]["code"] != "conversation_locked"
    # The slot of the turn that holds the key is not released by the recovered turn.
    assert host._running_turns.is_busy(("user", "conv_recovered"))  # pyright: ignore[reportPrivateUsage]
