# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import httpx
import pytest
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore, TaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Task, TaskState
from a2a_test_helpers import (  # pyright: ignore[reportMissingImports]  # pyrefly: ignore[missing-import]  # ty: ignore[import-not-found]
    FailingSessionStore,
    RecordingFoundryTaskStore,
    StaticSessionStoreProvider,
)
from agent_framework import Agent, AgentResponse, AgentResponseUpdate, AgentSession, Content, ResponseStream
from workflow_continuation_helpers import (  # pyright: ignore  # pyrefly: ignore  # ty: ignore[import-not-found]
    CONSENT_LINK,
    ScriptedToolClient,
    approval_agent,
    build_minimal_workflow,
    consent_error,
    tool_call,
    workflow_with_agent,
)

from agent_framework_foundry_hosting_a2a import A2AHostServer, A2AWorkflowHostServer
from agent_framework_foundry_hosting_a2a._a2a_agent import _ArtifactStream  # pyright: ignore[reportPrivateUsage]
from agent_framework_foundry_hosting_a2a._a2a_shared import FAILURE_MESSAGE

_HEADERS = {"A2A-Version": "1.0"}


def _card(**capabilities: Any) -> AgentCard:
    return AgentCard(
        name="agent",
        description="An agent for host tests",
        version="1.0.0",
        default_input_modes=["text"],
        default_output_modes=["text"],
        capabilities=AgentCapabilities(**capabilities),
        supported_interfaces=[
            AgentInterface(url="http://test/a2a", protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        skills=[AgentSkill(id="test", name="Test", description="Test skill.", tags=["test"])],
    )


def _host(agent: Any, **settings: Any) -> A2AHostServer:
    return A2AHostServer(agent, agent_card=_card(), agent_server_kwargs={"configure_observability": None}, **settings)


def _client(host: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=host), base_url="http://test")


def _message(*parts: dict[str, Any], task: dict[str, Any] | None = None, message_id: str = "m1") -> dict[str, Any]:
    message: dict[str, Any] = {"messageId": message_id, "role": "ROLE_USER", "parts": list(parts)}
    if task is not None:
        message.update(taskId=task["id"], contextId=task["contextId"])
    return message


async def _send(
    client: httpx.AsyncClient,
    message: dict[str, Any],
    *,
    return_immediately: bool = False,
    call_id: str | None = None,
) -> dict[str, Any]:
    headers = dict(_HEADERS)
    if call_id is not None:
        headers["x-agent-foundry-call-id"] = call_id
    response = await client.post(
        "/a2a",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "SendMessage",
            "params": {"message": message, "configuration": {"returnImmediately": return_immediately}},
        },
    )
    assert response.status_code == 200
    return response.json()


def _state(task: dict[str, Any]) -> str:
    return task["status"]["state"]


def _status_parts(task: dict[str, Any]) -> list[dict[str, Any]]:
    return task["status"].get("message", {}).get("parts", [])


def _request_ids(task: dict[str, Any]) -> list[str]:
    return [part["data"]["request_id"] for part in _status_parts(task) if "data" in part]


def _approval_reply(*request_ids: str, approved: bool = True) -> dict[str, Any]:
    return {"data": {"responses": {request_id: {"approved": approved} for request_id in request_ids}}}


def _approval_script() -> list[list[Content]]:
    return [[tool_call("delete_file", "c1", path="x")], [Content.from_text("done")]]


async def test_agent_turn_completes_with_a_text_artifact_and_serves_the_card() -> None:
    agent = Agent(client=ScriptedToolClient([[Content.from_text("hello")]]), name="agent")
    async with _client(_host(agent)) as client:
        card = await client.get("/a2a/.well-known/agent-card.json")
        task = (await _send(client, _message({"text": "hi"})))["result"]["task"]

    assert card.json()["name"] == "agent"
    assert _state(task) == "TASK_STATE_COMPLETED"
    assert [part["text"] for part in task["artifacts"][0]["parts"]] == ["hello"]


async def test_context_keeps_the_agent_session_across_tasks() -> None:
    client_script = ScriptedToolClient([[Content.from_text("first")], [Content.from_text("second")]])
    agent = Agent(client=client_script, name="agent")
    async with _client(_host(agent)) as client:
        first = (await _send(client, _message({"text": "one"})))["result"]["task"]
        follow_up = _message({"text": "two"}, message_id="m2")
        follow_up["contextId"] = first["contextId"]
        second = (await _send(client, follow_up))["result"]["task"]

    assert second["id"] != first["id"]
    assert _state(second) == "TASK_STATE_COMPLETED"
    assert [message.text for message in client_script.calls[-1] if message.role == "user"] == ["one", "two"]


async def test_approval_pauses_the_task_and_only_a_complete_decision_resumes_it() -> None:
    executed: list[str] = []
    async with _client(_host(approval_agent(_approval_script(), executed))) as client:
        task = (await _send(client, _message({"text": "delete x"})))["result"]["task"]
        (request_id,) = _request_ids(task)
        rejected = (await _send(client, _message({"text": "yes"}, task=task, message_id="m2")))["result"]["task"]
        resumed = (await _send(client, _message(_approval_reply(request_id), task=task, message_id="m3")))["result"][
            "task"
        ]

    assert _state(task) == "TASK_STATE_INPUT_REQUIRED"
    assert _state(rejected) == "TASK_STATE_INPUT_REQUIRED"
    assert _request_ids(rejected) == [request_id]
    assert "waiting for approval decisions" in _status_parts(rejected)[0]["text"]
    assert _state(resumed) == "TASK_STATE_COMPLETED"
    assert executed == ["delete_file:x"]


async def test_task_id_only_approval_resumes_after_sdk_eviction(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[str] = []
    host = _host(approval_agent(_approval_script(), executed), interrupted_task_timeout_seconds=0.01)
    registry = host._native_request_handler._active_task_registry  # pyright: ignore[reportPrivateUsage]
    evicted = asyncio.Event()
    remove_task = registry._remove_task  # pyright: ignore[reportPrivateUsage]

    async def signal_eviction(active_task: Any) -> None:
        await remove_task(active_task)
        evicted.set()

    monkeypatch.setattr(registry, "_remove_task", signal_eviction)
    async with _client(host) as client:
        task = (await _send(client, _message({"text": "delete x"})))["result"]["task"]
        (request_id,) = _request_ids(task)
        await asyncio.wait_for(evicted.wait(), 5)
        follow_up = _message(_approval_reply(request_id), message_id="m2")
        follow_up["taskId"] = task["id"]
        resumed = (await _send(client, follow_up))["result"]["task"]

    assert _state(resumed) == "TASK_STATE_COMPLETED"
    assert resumed["id"] == task["id"]
    assert resumed["contextId"] == task["contextId"]
    assert executed == ["delete_file:x"]


async def test_foundry_task_store_uses_the_current_call_id_for_retained_tasks() -> None:
    store = RecordingFoundryTaskStore()
    executed: list[str] = []
    host = _host(approval_agent(_approval_script(), executed), task_store=store)
    async with _client(host) as client:
        task = (await _send(client, _message({"text": "delete x"}), call_id="call-a"))["result"]["task"]
        (request_id,) = _request_ids(task)
        resumed = (
            await _send(
                client,
                _message(_approval_reply(request_id), task=task, message_id="m2"),
                call_id="call-b",
            )
        )["result"]["task"]

    assert _state(resumed) == "TASK_STATE_COMPLETED"
    assert ("save", "call-a") in store.operations
    assert ("get", "call-b") in store.operations
    assert ("save", "call-b") in store.operations


@pytest.mark.parametrize("unfinished", [False, True])
async def test_task_completion_uses_the_final_provider_response(
    unfinished: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def updates() -> AsyncIterator[AgentResponseUpdate]:
        yield AgentResponseUpdate(
            contents=[Content.from_text("partial")], continuation_token=None if unfinished else {}
        )

    agent = Agent(client=ScriptedToolClient([]), name="agent")
    monkeypatch.setattr(
        agent,
        "run",
        lambda *args, **kwargs: ResponseStream(
            updates(), finalizer=lambda _: AgentResponse(continuation_token={} if unfinished else None)
        ),
    )
    async with _client(_host(agent)) as client:
        task = (await _send(client, _message({"text": "hi"})))["result"]["task"]

    assert _state(task) == ("TASK_STATE_FAILED" if unfinished else "TASK_STATE_COMPLETED")
    if unfinished:
        assert _status_parts(task) == [{"text": "A2A hosting cannot resume an unfinished provider operation."}]


async def test_unknown_approval_id_keeps_the_task_waiting_without_running_the_tool() -> None:
    executed: list[str] = []
    async with _client(_host(approval_agent(_approval_script(), executed))) as client:
        task = (await _send(client, _message({"text": "delete x"})))["result"]["task"]
        reply = _message(_approval_reply("apr_unknown"), task=task, message_id="m2")
        still_waiting = (await _send(client, reply))["result"]["task"]

    assert _state(still_waiting) == "TASK_STATE_INPUT_REQUIRED"
    assert _request_ids(still_waiting) == _request_ids(task)
    assert executed == []


@pytest.mark.parametrize(
    ("second_turn", "second_state"),
    [
        ([tool_call("delete_file", "c2", path="y")], "TASK_STATE_INPUT_REQUIRED"),
        ([Content.from_text("never mind")], "TASK_STATE_COMPLETED"),
    ],
)
async def test_later_task_supersedes_an_earlier_task_approvals(second_turn: list[Content], second_state: str) -> None:
    executed: list[str] = []
    script = [[tool_call("delete_file", "c1", path="x")], second_turn, [Content.from_text("done")]]
    async with _client(_host(approval_agent(script, executed))) as client:
        first = (await _send(client, _message({"text": "delete x"})))["result"]["task"]
        second_message = _message({"text": "something else"}, message_id="m2")
        second_message["contextId"] = first["contextId"]
        second = (await _send(client, second_message))["result"]["task"]
        stale = await _send(client, _message(_approval_reply(*_request_ids(first)), task=first, message_id="m3"))

    assert _state(second) == second_state
    assert "superseded" in stale["error"]["message"]
    assert executed == []


async def test_artifact_stream_marks_an_already_published_snapshot_as_the_last_chunk() -> None:
    calls: list[tuple[list[Any], bool]] = []

    class RecordingUpdater:
        async def add_artifact(self, parts: list[Any], **kwargs: Any) -> None:
            calls.append((parts, kwargs["last_chunk"]))

    stream = _ArtifactStream(cast(Any, RecordingUpdater()), ["text"])
    await stream.add(AgentResponseUpdate(contents=[Content.from_text("hello")], role="assistant"))
    await stream.flush(last_chunk=True)
    await stream.flush(last_chunk=True)

    assert [last for _, last in calls] == [False, True]
    assert calls[0][0] == calls[1][0]


async def test_artifact_stream_preserves_replacements_and_message_boundaries() -> None:
    calls: list[tuple[list[Any], bool]] = []

    class RecordingUpdater:
        async def add_artifact(self, parts: list[Any], **kwargs: Any) -> None:
            calls.append((parts, kwargs["last_chunk"]))

    stream = _ArtifactStream(cast(Any, RecordingUpdater()), ["text"])
    await stream.add(AgentResponseUpdate(contents=[Content.from_text("draft")], role="assistant", message_id="m1"))
    await stream.flush(last_chunk=False)
    await stream.add(
        AgentResponseUpdate(
            contents=[Content.from_text("final")],
            role="assistant",
            message_id="m1",
            merge_mode="replace",
        )
    )
    await stream.flush(last_chunk=False)
    await stream.add(
        AgentResponseUpdate(
            contents=[tool_call("delete_file", "c1", path="x")],
            role="assistant",
            message_id="m2",
            merge_mode="replace",
        )
    )
    await stream.flush(last_chunk=True)

    assert [part.text for part in calls[0][0]] == ["draft"]
    assert [part.text for part in calls[1][0]] == ["final"]
    assert [part.text for part in calls[2][0]] == ["final"]


async def test_empty_same_message_replacement_clears_the_persisted_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_framework_foundry_hosting_a2a._a2a_agent._ARTIFACT_FLUSH_INTERVAL_SECONDS",
        0,
    )

    async def updates() -> AsyncIterator[AgentResponseUpdate]:
        yield AgentResponseUpdate(contents=[Content.from_text("draft")], role="assistant", message_id="m1")
        yield AgentResponseUpdate(contents=[], role="assistant", message_id="m1", merge_mode="replace")

    agent = Agent(client=ScriptedToolClient([[Content.from_text("unused")]]), name="agent")
    setattr(agent, "run", lambda *args, **kwargs: updates())
    async with _client(_host(agent)) as client:
        task = (await _send(client, _message({"text": "hi"})))["result"]["task"]
        response = await client.post(
            "/a2a",
            headers=_HEADERS,
            json={"jsonrpc": "2.0", "id": 2, "method": "GetTask", "params": {"id": task["id"]}},
        )
        stored = response.json()["result"]

    assert response.status_code == 200
    assert _state(stored) == "TASK_STATE_COMPLETED"
    assert stored["artifacts"]
    assert "parts" not in stored["artifacts"][0]


@pytest.mark.parametrize(
    ("occurrence_ids", "result_ids", "expected_state"),
    [
        pytest.param(["a", "b"], ["a"], "TASK_STATE_FAILED", id="reused-call-id"),
        pytest.param(["a", "b"], [None], "TASK_STATE_FAILED", id="ambiguous-legacy-result"),
        pytest.param(["a"], ["other"], "TASK_STATE_FAILED", id="wrong-occurrence"),
        pytest.param(["a", "b"], ["b", None], "TASK_STATE_COMPLETED", id="exact-then-unambiguous"),
        pytest.param(["a"], [None], "TASK_STATE_COMPLETED", id="unambiguous-legacy-result"),
    ],
)
async def test_function_results_settle_only_matching_caller_requests(
    occurrence_ids: list[str], result_ids: list[str | None], expected_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def updates() -> AsyncIterator[AgentResponseUpdate]:
        for occurrence_id in occurrence_ids:
            call = Content.from_function_call("shared", "caller_tool", id=occurrence_id)
            call.user_input_request = True
            yield AgentResponseUpdate(contents=[call], role="assistant")
        for result_id in result_ids:
            result = Content.from_function_result("shared", id=result_id, result="ok")
            yield AgentResponseUpdate(contents=[result], role="tool")

    agent = Agent(client=ScriptedToolClient([]), name="agent")
    monkeypatch.setattr(agent, "run", lambda *args, **kwargs: updates())
    async with _client(_host(agent)) as client:
        task = (await _send(client, _message({"text": "hi"})))["result"]["task"]

    assert _state(task) == expected_state
    if expected_state == "TASK_STATE_FAILED":
        assert _status_parts(task) == [{"text": FAILURE_MESSAGE}]


async def test_computer_result_can_have_a_different_provider_item_id(monkeypatch: pytest.MonkeyPatch) -> None:
    async def updates() -> AsyncIterator[AgentResponseUpdate]:
        call = Content.from_computer_tool_call(id="cu_1", call_id="shared", actions=[{"type": "screenshot"}])
        yield AgentResponseUpdate(contents=[call], role="assistant")
        result = Content.from_computer_tool_result(id="cco_1", call_id="shared")
        yield AgentResponseUpdate(contents=[result], role="tool")

    agent = Agent(client=ScriptedToolClient([]), name="agent")
    monkeypatch.setattr(agent, "run", lambda *args, **kwargs: updates())
    async with _client(_host(agent)) as client:
        task = (await _send(client, _message({"text": "hi"})))["result"]["task"]

    assert _state(task) == "TASK_STATE_COMPLETED"


async def test_consent_request_marks_the_task_auth_required_and_resumes_with_task_id() -> None:
    async def consent_stream(session: AgentSession) -> AsyncIterator[AgentResponseUpdate]:
        if not session.state.get("consent_requested"):
            session.state["consent_requested"] = True
            raise consent_error()
        yield AgentResponseUpdate(contents=[Content.from_text("consented")], role="assistant")

    class ConsentAgent:
        id = "consent"
        name = "agent"
        description = "An agent that needs consent"

        def run(self, messages: Any = None, *, stream: bool = False, session: Any = None, **_: Any) -> Any:
            return consent_stream(session)

        def create_session(self, **kwargs: Any) -> Any:
            raise NotImplementedError

        def get_session(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

    async with _client(_host(ConsentAgent())) as client:
        task = (await _send(client, _message({"text": "search"})))["result"]["task"]
        invalid = _message({"url": "urn:example:attachment", "mediaType": "text/plain"}, task=task, message_id="m2")
        rejected = (await _send(client, invalid))["result"]["task"]
        follow_up = _message({"text": "search"}, message_id="m3")
        follow_up["taskId"] = task["id"]
        resumed = (await _send(client, follow_up))["result"]["task"]

    assert _state(task) == "TASK_STATE_AUTH_REQUIRED"
    assert _state(rejected) == "TASK_STATE_AUTH_REQUIRED"
    assert rejected["id"] == task["id"]
    consent = [part["data"] for part in _status_parts(task) if "data" in part]
    assert consent == [{"type": "oauth_consent_request", "consent_link": CONSENT_LINK, "server_label": "learn"}]
    assert _status_parts(rejected) == [
        {"text": "An A2A attachment URI is invalid or uses a disallowed scheme."},
        {"data": consent[0]},
    ]
    assert _state(resumed) == "TASK_STATE_COMPLETED"
    assert resumed["contextId"] == task["contextId"]


async def test_disallowed_consent_origin_fails_without_sending_the_link() -> None:
    async def consent_stream() -> AsyncIterator[AgentResponseUpdate]:
        raise consent_error("https://evil.example.com/authorize")
        yield  # pragma: no cover

    agent = Agent(client=ScriptedToolClient([[Content.from_text("unused")]]), name="agent")
    setattr(agent, "run", lambda *args, **kwargs: consent_stream())
    async with _client(_host(agent)) as client:
        task = (await _send(client, _message({"text": "search"})))["result"]["task"]

    assert _state(task) == "TASK_STATE_FAILED"
    assert "evil" not in str(task)


async def test_consent_error_is_not_auth_required_when_session_persistence_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def consent_stream() -> AsyncIterator[AgentResponseUpdate]:
        raise consent_error()
        yield  # pragma: no cover

    agent = Agent(client=ScriptedToolClient([[Content.from_text("unused")]]), name="agent")
    monkeypatch.setattr(agent, "run", lambda *args, **kwargs: consent_stream())
    store = FailingSessionStore()
    store.fail_next_set = True
    provider = StaticSessionStoreProvider(store)
    async with _client(_host(agent, agent_session_store_provider=provider)) as client:
        task = (await _send(client, _message({"text": "search"})))["result"]["task"]

    assert _state(task) == "TASK_STATE_FAILED"


@pytest.mark.parametrize(("sensitive_data_enabled", "logs_secret"), [(False, False), (True, True)])
async def test_agent_failure_sanitizes_task_and_gates_log_details(
    sensitive_data_enabled: bool,
    logs_secret: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        "agent_framework_foundry_hosting_a2a._a2a_shared.OBSERVABILITY_SETTINGS",
        SimpleNamespace(SENSITIVE_DATA_ENABLED=sensitive_data_enabled),
    )

    def explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secret detail")

    agent = Agent(client=ScriptedToolClient([[Content.from_text("unused")]]), name="agent")
    setattr(agent, "run", explode)
    caplog.set_level(logging.ERROR)
    async with _client(_host(agent)) as client:
        task = (await _send(client, _message({"text": "hi"})))["result"]["task"]

    assert _state(task) == "TASK_STATE_FAILED"
    assert _status_parts(task) == [{"text": FAILURE_MESSAGE}]
    assert "secret" not in str(task)
    assert "error_type=RuntimeError" in caplog.text
    assert ("secret detail" in caplog.text) is logs_secret


async def test_input_outside_the_card_modes_is_rejected() -> None:
    agent = Agent(client=ScriptedToolClient([[Content.from_text("unused")]]), name="agent")
    async with _client(_host(agent)) as client:
        body = await _send(client, _message({"raw": "AAEC", "mediaType": "image/png"}))

    assert "not included in the advertised modes" in body["error"]["message"]


@pytest.mark.parametrize(
    ("part", "schemes", "expected_error"),
    [
        ({"url": "https://example.com/note.txt", "mediaType": "text/plain"}, None, None),
        ({"url": "data:,hello"}, None, None),
        ({"url": "data:text/plain,hello", "mediaType": "TEXT/PLAIN"}, None, None),
        ({"url": "data:text/plain,hello", "mediaType": "image/png"}, None, "does not match"),
        ({"url": "data:text/csv,a,b"}, None, "not included in the advertised modes"),
        ({"url": "data:text/plain"}, None, "invalid metadata"),
        ({"url": "urn:example:note", "mediaType": "text/plain"}, None, "disallowed scheme"),
        ({"url": "urn:example:note", "mediaType": "text/plain"}, {"URN"}, None),
        ({"url": "https://example.com/note.txt", "mediaType": "text/plain"}, set(), "disallowed scheme"),
    ],
)
async def test_inbound_url_attachment_policy(
    part: dict[str, str], schemes: set[str] | None, expected_error: str | None
) -> None:
    scripted = ScriptedToolClient([[Content.from_text("ok")]])
    agent = Agent(client=scripted, name="agent")
    card = _card()
    card.default_input_modes[:] = ["text/plain", "image/png"]
    server_kwargs = {"configure_observability": None}
    if schemes is None:
        host = A2AHostServer(agent, agent_card=card, agent_server_kwargs=server_kwargs)
    else:
        host = A2AHostServer(agent, agent_card=card, agent_server_kwargs=server_kwargs, allowed_uri_schemes=schemes)

    async with _client(host) as client:
        body = await _send(client, _message(part))

    if expected_error is not None:
        assert expected_error in body["error"]["message"]
        assert scripted.calls == []
    else:
        assert _state(body["result"]["task"]) == "TASK_STATE_COMPLETED"
        attachment = scripted.calls[0][0].contents[0]
        assert attachment.uri == part["url"]
        assert attachment.media_type == part.get("mediaType", "text/plain")


async def test_hosted_request_without_platform_identity_is_rejected() -> None:
    agent = Agent(client=ScriptedToolClient([[Content.from_text("unused")]]), name="agent")
    host = _host(agent)
    host.config.is_hosted = True
    async with _client(host) as client:
        body = await _send(client, _message({"text": "hi"}))

    assert "trusted user ID and call ID" in body["error"]["message"]


@pytest.mark.parametrize(
    ("capabilities", "match"),
    [({"push_notifications": True}, "push notifications"), ({"extended_agent_card": True}, "extended agent card")],
)
def test_card_rejects_unsupported_capabilities(capabilities: dict[str, bool], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        A2AHostServer(cast(Any, lambda request: None), agent_card=_card(**capabilities))


def test_hosts_reject_non_native_cards() -> None:
    with pytest.raises(TypeError, match="AgentCard"):
        A2AHostServer(cast(Any, lambda request: None), agent_card=cast(Any, {"name": "agent"}))


def _workflow_host(factory: Callable[[Any], Any] | None = None) -> A2AWorkflowHostServer:
    return A2AWorkflowHostServer(
        factory or (lambda request: build_minimal_workflow()),
        agent_card=_card(),
        agent_server_kwargs={"configure_observability": None},
    )


async def test_workflow_task_returns_its_outputs_as_an_artifact() -> None:
    async with _client(_workflow_host()) as client:
        task = (await _send(client, _message({"text": "echo me"})))["result"]["task"]

    assert _state(task) == "TASK_STATE_COMPLETED"
    assert [part["text"] for part in task["artifacts"][0]["parts"]] == ["echo me"]


@pytest.mark.parametrize("scenario", ["success", "invalid_input", "run_failure"])
async def test_workflow_closes_context_managed_agents_on_every_exit(
    scenario: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    events: list[str] = []

    class ContextManagedAgent(Agent[Any]):
        async def __aenter__(self) -> ContextManagedAgent:
            events.append("enter")
            return self

        async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
            events.append("exit")

    def factory(request: Any) -> Any:
        agent = ContextManagedAgent(client=ScriptedToolClient([[Content.from_text("done")]]), name="managed")
        if scenario == "run_failure":

            def explode(*args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("secret workflow detail")

            setattr(agent, "run", explode)
        return workflow_with_agent(agent)

    monkeypatch.setattr(
        "agent_framework_foundry_hosting_a2a._a2a_shared.OBSERVABILITY_SETTINGS",
        SimpleNamespace(SENSITIVE_DATA_ENABLED=False),
    )
    caplog.set_level(logging.ERROR)
    message = (
        _message({"raw": "AAEC", "mediaType": "image/png"})
        if scenario == "invalid_input"
        else _message({"text": "hello"})
    )
    async with _client(_workflow_host(factory)) as client:
        body = await _send(client, message)

    if scenario == "success":
        assert _state(body["result"]["task"]) == "TASK_STATE_COMPLETED"
    elif scenario == "invalid_input":
        assert "error" in body
    else:
        assert _state(body["result"]["task"]) == "TASK_STATE_FAILED"
        assert "error_type=RuntimeError" in caplog.text
        assert "secret workflow detail" not in caplog.text
    assert events == ["enter", "exit"]


async def test_workflow_tasks_cannot_be_continued() -> None:
    async with _client(_workflow_host()) as client:
        task = (await _send(client, _message({"text": "echo me"})))["result"]["task"]
        task["status"]["state"] = "TASK_STATE_INPUT_REQUIRED"
        body = await _send(client, _message({"text": "again"}, task=task, message_id="m2"))

    assert "error" in body


async def test_workflow_factory_failure_reports_only_host_authored_text(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        "agent_framework_foundry_hosting_a2a._a2a_shared.OBSERVABILITY_SETTINGS",
        SimpleNamespace(SENSITIVE_DATA_ENABLED=False),
    )

    def explode(request: Any) -> Any:
        raise RuntimeError("secret detail")

    caplog.set_level(logging.ERROR)
    async with _client(_workflow_host(explode)) as client:
        body = await _send(client, _message({"text": "echo me"}))

    assert body["error"]["message"] == FAILURE_MESSAGE
    assert "error_type=RuntimeError" in caplog.text
    assert "secret detail" not in caplog.text


async def test_cancelled_workflow_closes_context_managed_agent() -> None:
    started = asyncio.Event()
    events: list[str] = []

    class ContextManagedAgent(Agent[Any]):
        async def __aenter__(self) -> ContextManagedAgent:
            events.append("enter")
            return self

        async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
            events.append("exit")

    def factory(request: Any) -> Any:
        agent = ContextManagedAgent(client=ScriptedToolClient([[Content.from_text("unused")]]), name="managed")

        async def blocked_run(*args: Any, **kwargs: Any) -> Any:
            started.set()
            await asyncio.Event().wait()

        setattr(agent, "run", blocked_run)
        return workflow_with_agent(agent)

    async with _client(_workflow_host(factory)) as client:
        response = await client.post(
            "/a2a",
            headers=_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "SendMessage",
                "params": {"message": _message({"text": "hi"}), "configuration": {"returnImmediately": True}},
            },
        )
        task = response.json()["result"]["task"]
        await asyncio.wait_for(started.wait(), 5)
        cancelled = await client.post(
            "/a2a",
            headers=_HEADERS,
            json={"jsonrpc": "2.0", "id": 2, "method": "CancelTask", "params": {"id": task["id"]}},
        )

    assert _state(cancelled.json()["result"]) == "TASK_STATE_CANCELED"
    assert events == ["enter", "exit"]


async def test_cancelled_task_stays_cancelled_and_frees_its_context() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_stream() -> AsyncIterator[AgentResponseUpdate]:
        started.set()
        await release.wait()
        yield AgentResponseUpdate(contents=[Content.from_text("late")], role="assistant")

    agent = Agent(client=ScriptedToolClient([[Content.from_text("next")]]), name="agent")
    original_run = agent.run
    calls = 0

    def run(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return blocked_stream() if calls == 1 else original_run(*args, **kwargs)

    setattr(agent, "run", run)
    session_store = FailingSessionStore()
    provider = StaticSessionStoreProvider(session_store)
    task_store = RecordingFoundryTaskStore()
    async with _client(_host(agent, agent_session_store_provider=provider, task_store=task_store)) as client:
        response = await client.post(
            "/a2a",
            headers={**_HEADERS, "x-agent-foundry-call-id": "call-start"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "SendMessage",
                "params": {"message": _message({"text": "hi"}), "configuration": {"returnImmediately": True}},
            },
        )
        task = response.json()["result"]["task"]
        await asyncio.wait_for(started.wait(), 5)
        session_store.fail_next_set = True
        cancelled = await client.post(
            "/a2a",
            headers={**_HEADERS, "x-agent-foundry-call-id": "call-cancel"},
            json={"jsonrpc": "2.0", "id": 2, "method": "CancelTask", "params": {"id": task["id"]}},
        )
        release.set()
        follow_up = _message({"text": "again"}, message_id="m2")
        follow_up["contextId"] = task["contextId"]
        next_task = (await _send(client, follow_up, call_id="call-next"))["result"]["task"]
        stored = await client.post(
            "/a2a",
            headers={**_HEADERS, "x-agent-foundry-call-id": "call-read"},
            json={"jsonrpc": "2.0", "id": 3, "method": "GetTask", "params": {"id": task["id"]}},
        )

    assert _state(cancelled.json()["result"]) == "TASK_STATE_CANCELED"
    assert _state(stored.json()["result"]) == "TASK_STATE_CANCELED"
    assert "artifacts" not in stored.json()["result"]
    assert _state(next_task) == "TASK_STATE_COMPLETED"
    assert ("get", "call-cancel") in task_store.operations
    assert ("save", "call-cancel") in task_store.operations


async def test_shared_unversioned_store_only_allows_the_executing_replica_to_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()

    async def blocked_stream() -> AsyncIterator[AgentResponseUpdate]:
        started.set()
        yield await asyncio.Future[AgentResponseUpdate]()

    agent = Agent(client=ScriptedToolClient([]), name="agent")
    monkeypatch.setattr(agent, "run", lambda *args, **kwargs: blocked_stream())
    store = Mock(spec=TaskStore, wraps=InMemoryTaskStore())
    owner = _host(agent, task_store=store)
    other = _host(agent, task_store=store)
    registry = other._native_request_handler._active_task_registry  # pyright: ignore[reportPrivateUsage]
    async with _client(owner) as issuer, _client(other) as replica:
        task = (await _send(issuer, _message({"text": "hi"}), return_immediately=True))["result"]["task"]
        await asyncio.wait_for(started.wait(), 5)
        cancel = {"jsonrpc": "2.0", "id": 2, "method": "CancelTask", "params": {"id": task["id"]}}
        try:
            continued = await _send(replica, _message({"text": "continue"}, task=task), return_immediately=True)
            assert continued["error"]["message"] == "This task is still running and cannot be continued."
            response = await replica.post("/a2a", headers=_HEADERS, json=cancel)
            assert response.json()["error"]["message"] == "Only the replica running this task can cancel it."

            # A registry entry can represent observation rather than execution.
            await registry.get_or_create(task["id"], ServerCallContext())
            response = await replica.post("/a2a", headers=_HEADERS, json=cancel)
            assert response.json()["error"]["message"] == "Only the replica running this task can cancel it."
        finally:
            cancelled = await issuer.post("/a2a", headers=_HEADERS, json=cancel)
            await other._dispatch_shutdown()  # pyright: ignore[reportPrivateUsage]

    assert _state(cancelled.json()["result"]) == "TASK_STATE_CANCELED"


@pytest.mark.parametrize("release_during_grace_period", [True, False])
async def test_shutdown_waits_for_task_persistence_up_to_the_grace_period(
    release_during_grace_period: bool,
) -> None:
    saving = asyncio.Event()
    release = asyncio.Event()

    class DelayedStore(InMemoryTaskStore):
        async def save(self, task: Task, context: ServerCallContext) -> None:
            if task.status.state == TaskState.TASK_STATE_COMPLETED:
                saving.set()
                await release.wait()
            await super().save(task, context)

    store = DelayedStore()
    agent = Agent(client=ScriptedToolClient([[Content.from_text("done")]]), name="agent")
    host = _host(agent, task_store=store, shutdown_grace_period_seconds=1)
    async with _client(host) as client:
        task = (await _send(client, _message({"text": "hi"}), return_immediately=True))["result"]["task"]
        await asyncio.wait_for(saving.wait(), 5)
        shutdown = asyncio.create_task(host._dispatch_shutdown())  # pyright: ignore[reportPrivateUsage]
        try:
            done, _ = await asyncio.wait({shutdown}, timeout=0.05)
            assert not done
            if release_during_grace_period:
                release.set()
            await asyncio.wait_for(shutdown, 5)
        finally:
            release.set()

    stored = await store.get(task["id"], ServerCallContext())
    assert stored is not None
    expected = TaskState.TASK_STATE_COMPLETED if release_during_grace_period else TaskState.TASK_STATE_WORKING
    assert stored.status.state == expected
