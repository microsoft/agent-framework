# Copyright (c) Microsoft. All rights reserved.

"""Unit tests for InvocationsHostServer.

These tests exercise ``InvocationsHostServer`` directly by constructing the
host, driving the shared partition-key helper and ``_handle_invoke`` with a fake agent and
mock requests. The Foundry request context is injected via the public
``set_request_context`` / ``reset_request_context`` helpers rather than by
patching, matching the style used in ``test_toolbox.py``.
"""

from __future__ import annotations

import asyncio
import gc
import json
import threading
import uuid
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from itertools import product
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from agent_framework import (
    Agent,
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    BaseChatClient,
    ChatMiddlewareLayer,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    Executor,
    FunctionInvocationLayer,
    FunctionTool,
    InMemoryHistoryProvider,
    Message,
    ResponseStream,
    ServiceSessionId,
    SessionStore,
    WorkflowAgent,
    WorkflowBuilder,
    WorkflowContext,
    handler,
    normalize_messages,
    tool,
)
from agent_framework.observability import OBSERVABILITY_SETTINGS
from agent_framework.openai import OpenAIChatOptions
from agent_framework_foundry_hosting import (
    AgentSessionConflictError,
    InvalidHostedRequest,
    ParsedHostedAgentRequest,
    StoreProvider,
)
from agent_framework_foundry_hosting._agents_shared import (
    AgentSessionStoreProvider,
    FoundryAgentSessionStore,
)
from azure.ai.agentserver.core import (
    AgentConfig,
    FoundryAgentRequestContext,
    get_request_context,
    reset_request_context,
    set_request_context,
)
from azure.ai.agentserver.core.storage import FoundryStateStore
from starlette.datastructures import QueryParams
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response, StreamingResponse
from workflow_continuation_helpers import (  # pyright: ignore[reportMissingImports]  # pyrefly: ignore[missing-import]
    CONSENT_LINK,
    ScriptedToolClient,
    SubclassedSessionStoreProvider,
    approval_agent,
    build_host,
    consent_error,
    consent_tool,
    invoke_agent,
    reply_to_requests,
    tool_call,
)

from agent_framework_foundry_hosting_invocations import (
    InvocationsHostServer,
)
from agent_framework_foundry_hosting_invocations._invocations_shared import invocation_partition_key

pytestmark = pytest.mark.filterwarnings("ignore:.*SessionStore is experimental.*")

# region Helpers


def _mock_session_store() -> MagicMock:
    store = MagicMock(spec=SessionStore)
    store.get.return_value = None
    return store


class _SessionStoreProvider(StoreProvider[SessionStore]):
    def __init__(self, store: SessionStore) -> None:
        self.store = store
        self.contexts: list[FoundryAgentRequestContext] = []

    def get_store(self, *, config: AgentConfig, platform_context: FoundryAgentRequestContext) -> SessionStore:
        self.contexts.append(platform_context)
        return self.store


class _FakeAgent:
    """Minimal agent implementing the ``SupportsAgentRun`` protocol.

    ``run`` returns an awaitable when ``stream`` is ``False`` and an async
    iterator when ``stream`` is ``True``. Call arguments are recorded on
    ``calls`` for assertions.
    """

    def __init__(
        self,
        *,
        response: AgentResponse | None = None,
        stream_updates: list[AgentResponseUpdate] | None = None,
        update_session: Callable[[AgentSession], None] | None = None,
    ) -> None:
        self.id = "fake-agent"
        self.name: str | None = "Fake Agent"
        self.description: str | None = "A fake agent for testing"
        self._response = response
        self._stream_updates = stream_updates or []
        self.calls: list[dict[str, Any]] = []
        self.default_options: dict[str, Any] = {}
        self._update_session = update_session

    def run(
        self,
        messages: Any = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> Any:
        self.calls.append({
            "messages": messages,
            "stream": stream,
            "session": session,
            "options": kwargs.get("options"),
        })
        if session is not None and self._update_session is not None:
            self._update_session(session)
        if stream:

            async def _gen() -> AsyncIterator[AgentResponseUpdate]:
                for update in self._stream_updates:
                    yield update

            return _gen()

        async def _run() -> AgentResponse:
            assert self._response is not None
            return self._response

        return _run()

    def create_session(self, *, session_id: str | None = None) -> AgentSession:
        return AgentSession(session_id=session_id)

    def get_session(
        self,
        service_session_id: str | ServiceSessionId,
        *,
        session_id: str | None = None,
    ) -> AgentSession:
        return AgentSession(service_session_id=service_session_id, session_id=session_id)


class _ContextAgent(_FakeAgent):
    def __init__(
        self,
        events: list[str],
        *,
        response: AgentResponse | None = None,
        stream_updates: list[AgentResponseUpdate] | None = None,
    ) -> None:
        super().__init__(response=response, stream_updates=stream_updates)
        self._events = events

    async def __aenter__(self) -> _ContextAgent:
        self._events.append("enter")
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._events.append("exit")

    def run(
        self,
        messages: Any = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> Any:
        self._events.append("run")
        result = super().run(messages, stream=stream, session=session, **kwargs)
        if not stream:
            return result

        async def _gen() -> AsyncIterator[AgentResponseUpdate]:
            try:
                async for update in result:
                    yield update
            finally:
                self._events.append("stream_close")

        return _gen()


class _UnusedChatClient(BaseChatClient[Any]):
    """Fail if an invalid agent reaches model execution."""

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        raise AssertionError("The agent should be rejected before inference.")


def _make_agent(
    *,
    response_text: str | None = None,
    stream_texts: list[str] | None = None,
    update_session: Callable[[AgentSession], None] | None = None,
) -> _FakeAgent:
    """Build a ``_FakeAgent`` from plain text for non-streaming/streaming runs."""
    response = None
    if response_text is not None:
        response = AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text(response_text)])])
    stream_updates = None
    if stream_texts is not None:
        stream_updates = [AgentResponseUpdate(contents=[Content.from_text(t)]) for t in stream_texts]
    return _FakeAgent(response=response, stream_updates=stream_updates, update_session=update_session)


class _NoOptionsAgent:
    """Implement SupportsAgentRun without accepting the optional run-options argument."""

    def __init__(self) -> None:
        self._agent = _make_agent(response_text="ok", stream_texts=["ok"])
        self.id = self._agent.id
        self.name = self._agent.name
        self.description = self._agent.description
        self.calls = self._agent.calls

    def run(
        self,
        messages: Any = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> Any:
        return self._agent.run(messages, stream=stream, session=session)

    def create_session(self, *, session_id: str | None = None) -> AgentSession:
        return self._agent.create_session(session_id=session_id)

    def get_session(
        self,
        service_session_id: str | ServiceSessionId,
        *,
        session_id: str | None = None,
    ) -> AgentSession:
        return self._agent.get_session(service_session_id, session_id=session_id)


def _make_request(payload: dict[str, Any], *, agent_session_id: str | None = None) -> Request:
    """Build a mock Starlette request whose ``json()`` returns ``payload``."""
    request = MagicMock(spec=Request)
    request.json = AsyncMock(return_value=payload)
    request.query_params = (
        QueryParams({"agent_session_id": agent_session_id}) if agent_session_id is not None else QueryParams()
    )
    return request


@contextmanager
def _request_context(
    *,
    call_id: str | None = None,
    user_id: str | None = None,
    session_id: str | None = None,
) -> Generator[None]:
    """Install a Foundry request context for the duration of the block."""
    token = set_request_context(FoundryAgentRequestContext(call_id=call_id, user_id=user_id, session_id=session_id))
    try:
        yield
    finally:
        reset_request_context(token)


async def _collect_stream(response: StreamingResponse) -> str:
    """Concatenate the string chunks produced by a StreamingResponse."""
    chunks: list[str] = []
    async for chunk in response.body_iterator:
        chunks.append(chunk if isinstance(chunk, str) else bytes(chunk).decode())
    return "".join(chunks)


def _parse_sse_events(body: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for frame in body.split("\n\n"):
        if frame.startswith("event: "):
            event, data = frame.split("\n", 1)
            events.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return events


async def _success_text(response: Response) -> str:
    assert response.status_code == 200
    if isinstance(response, StreamingResponse):
        events = _parse_sse_events(await _collect_stream(response))
        assert [event for event, _ in events][-1] == "done"
        assert all(event in ("delta", "done") for event, _ in events)
        return "".join(data["text"] for event, data in events if event == "delta")
    assert response.media_type == "application/json"
    return json.loads(bytes(response.body))["response"]


class _EchoExecutor(Executor):
    def __init__(self) -> None:
        super().__init__("echo")

    @handler
    async def echo(self, messages: list[Message], ctx: WorkflowContext[str, str]) -> None:
        await ctx.yield_output(messages[-1].text)


def _make_workflow_agent() -> WorkflowAgent:
    return WorkflowBuilder(name="legacy", start_executor=_EchoExecutor()).build().as_agent()


async def _invoke_text(server: InvocationsHostServer, message: str) -> str:
    request = _make_request({"messages": message})
    with _request_context(session_id="session"):
        response = await server._handle_invoke(request)  # pyright: ignore[reportPrivateUsage]
    return await _success_text(response)


# endregion


class TestSessionLifecycle:
    async def test_default_invocations_keys_do_not_collide_with_responses_keys_in_the_shared_store(self) -> None:
        storage_keys: list[str] = []
        store_names: list[str] = []
        save = FoundryAgentSessionStore.set
        real_get_or_create = FoundryStateStore.get_or_create
        turns: list[int] = []

        async def record_save(store: FoundryAgentSessionStore, key: str, session: AgentSession) -> None:
            storage_keys.append(key)
            await save(store, key, session)

        async def capture_store_name(name: str, *, user_isolation: bool) -> FoundryStateStore:
            store_names.append(name)
            return await real_get_or_create(name, user_isolation=user_isolation)

        def update_session(session: AgentSession) -> None:
            session.state["turn"] = session.state.get("turn", 0) + 1
            turns.append(session.state["turn"])

        server = InvocationsHostServer(_make_agent(response_text="ok", update_session=update_session))
        with (
            _request_context(session_id="session"),
            patch.object(FoundryAgentSessionStore, "set", record_save),
            patch("azure.ai.agentserver.core.storage.FoundryStateStore.get_or_create", new=capture_store_name),
        ):
            await server._handle_invoke(_make_request({"messages": "one"}))  # pyright: ignore[reportPrivateUsage]

        # The default provider uses the store that the Responses agent host uses, with its own key prefix.
        assert set(store_names) == {"agent_sessions"}
        assert storage_keys == ["invocations/session"]
        # A Responses conversation with the same ID as the Invocations session is a different item.
        responses_store = FoundryAgentSessionStore(FoundryAgentRequestContext())
        assert await responses_store.get("session") is None
        responses_session = AgentSession(session_id="responses-session")
        responses_session.state["protocol"] = "responses"
        await responses_store.set("session", responses_session)
        with _request_context(session_id="session"):
            await server._handle_invoke(_make_request({"messages": "two"}))  # pyright: ignore[reportPrivateUsage]
        assert turns == [1, 2]
        restored = await responses_store.get("session")
        assert restored is not None
        assert restored.state == {"protocol": "responses"}
        stored = await responses_store.get("invocations/session")
        assert stored is not None and stored.session_id == "session" and stored.state["turn"] == 2

    async def test_supplied_provider_keeps_unprefixed_keys_and_its_store_name(self) -> None:
        store_names: list[str] = []
        real_get_or_create = FoundryStateStore.get_or_create

        async def capture_store_name(name: str, *, user_isolation: bool) -> FoundryStateStore:
            store_names.append(name)
            return await real_get_or_create(name, user_isolation=user_isolation)

        def update_session(session: AgentSession) -> None:
            session.state["turn"] = session.state.get("turn", 0) + 1

        # Data written before the default store name changed stays readable through the old name.
        legacy = FoundryAgentSessionStore(FoundryAgentRequestContext(), store_name="invocation_sessions")
        earlier = AgentSession(session_id="session")
        earlier.state["turn"] = 4
        await legacy.set("session", earlier)

        agent = _make_agent(response_text="ok", update_session=update_session)
        server = InvocationsHostServer(
            agent, agent_session_store_provider=AgentSessionStoreProvider(store_name="invocation_sessions")
        )
        with (
            _request_context(session_id="session"),
            patch("azure.ai.agentserver.core.storage.FoundryStateStore.get_or_create", new=capture_store_name),
        ):
            await server._handle_invoke(_make_request({"messages": "next"}))  # pyright: ignore[reportPrivateUsage]

        assert set(store_names) == {"invocation_sessions"}
        assert agent.calls[-1]["session"].state["turn"] == 5
        assert await legacy.get("invocations/session") is None

    @pytest.mark.parametrize("provider_type", [None, AgentSessionStoreProvider, SubclassedSessionStoreProvider])
    @pytest.mark.parametrize("stream", [False, True])
    async def test_default_hosted_invocations_isolate_sandboxes_and_users(
        self, stream: bool, provider_type: type[AgentSessionStoreProvider] | None
    ) -> None:
        store_names: list[str] = []
        real_get_or_create = FoundryStateStore.get_or_create

        async def capture_store_name(name: str, *, user_isolation: bool) -> FoundryStateStore:
            assert user_isolation is True
            store_names.append(name)
            return await real_get_or_create(name, user_isolation=user_isolation)

        def update_session(session: AgentSession) -> None:
            session.state["turn"] = session.state.get("turn", 0) + 1

        agent = _make_agent(response_text="ok", stream_texts=["ok"], update_session=update_session)
        identities = [("sandbox-a", "user-1"), ("sandbox-b", "user-1"), ("sandbox-a", "user-2")]

        with patch(
            "azure.ai.agentserver.core.storage.FoundryStateStore.get_or_create",
            new=capture_store_name,
        ):
            for round_number in (1, 2):
                for sandbox_id, user_id in identities:
                    # A subclass of the default provider takes the same verified scope as the default itself.
                    server = InvocationsHostServer(
                        agent,
                        agent_session_store_provider=(
                            None if provider_type is None else provider_type(store_name="custom_sessions")
                        ),
                    )
                    server.config.is_hosted = True
                    server.config.session_id = ""
                    with _request_context(call_id=f"call-{round_number}", user_id=user_id, session_id=sandbox_id):
                        response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                            _make_request({"messages": "next", "stream": stream}, agent_session_id=sandbox_id)
                        )
                        assert await _success_text(response) == "ok"
                    assert agent.calls[-1]["session"].state["turn"] == round_number

        assert len(store_names) == 12
        assert len(set(store_names)) == len(identities)
        root = "agent_sessions" if provider_type is None else "custom_sessions"
        assert all(name.startswith(f"{root}/v2/") and len(name) <= 128 for name in store_names)
        assert all("sandbox" not in name and "user" not in name for name in store_names)

    @pytest.mark.parametrize("spec_version", ["2.0", "2.4"])
    @pytest.mark.parametrize("keep_alive", [False, True])
    async def test_disconnect_closes_stream_before_session_save(self, spec_version: str, keep_alive: bool) -> None:
        entered = asyncio.Event()
        disconnected = asyncio.Event()
        saved: list[dict[str, Any]] = []
        pump: asyncio.Task[Any] | None = None
        store = _mock_session_store()

        async def save(key: str, session: AgentSession) -> None:
            saved.append(dict(session.state))

        store.set.side_effect = save

        class IdleAgent(_FakeAgent):
            def run(
                self, messages: Any = None, *, stream: bool = False, session: AgentSession | None = None, **kwargs: Any
            ) -> Any:
                async def updates() -> AsyncIterator[AgentResponseUpdate]:
                    nonlocal pump
                    assert session is not None
                    pump = asyncio.current_task()
                    entered.set()
                    try:
                        if not keep_alive:
                            yield AgentResponseUpdate(contents=[Content.from_text("first")])
                        await asyncio.Event().wait()
                        yield AgentResponseUpdate(contents=[Content.from_text("unused")])
                    finally:
                        await asyncio.sleep(0)
                        session.state["closed"] = True

                return updates()

        server = InvocationsHostServer(IdleAgent(), agent_session_store_provider=_SessionStoreProvider(store))
        server.config.sse_keepalive_interval = 1 if keep_alive else 0
        body = json.dumps({"messages": "hello", "stream": True}).encode()
        received = False

        async def receive() -> Any:
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": body}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message: Any) -> None:
            expected = b": keep-alive\n\n" if keep_alive else b"first"
            if message["type"] == "http.response.body" and expected in message.get("body", b""):
                assert entered.is_set()
                if spec_version == "2.4":
                    raise OSError("disconnected while idle")
                disconnected.set()
                await asyncio.Event().wait()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": spec_version},
            "method": "POST",
            "scheme": "http",
            "path": "/invocations",
            "root_path": "",
            "query_string": b"agent_session_id=session",
            "headers": [(b"content-type", b"application/json")],
            "server": ("test", 80),
            "client": ("test", 1234),
        }
        try:
            if spec_version == "2.4":
                with pytest.raises(ClientDisconnect):
                    await asyncio.wait_for(server(scope, receive, send), timeout=5)
            else:
                await asyncio.wait_for(server(scope, receive, send), timeout=5)
            assert saved == [{"closed": True}]
            assert pump is not None
            if keep_alive:
                assert pump.done()
        finally:
            if keep_alive and pump is not None and not pump.done():
                pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)

    @pytest.mark.parametrize("stream", [False, True])
    async def test_function_history_is_restored_without_reexecuting_completed_tool(self, stream: bool) -> None:
        executed: list[str] = []

        @tool
        def remember() -> str:
            """Record a single completed tool call."""
            executed.append("called")
            return "remembered"

        class HistoryClient(FunctionInvocationLayer[Any], ChatMiddlewareLayer[Any], BaseChatClient[Any]):
            def __init__(self) -> None:
                super().__init__(middleware=[])
                self.calls: list[list[Message]] = []

            def _inner_get_response(
                self,
                *,
                messages: Sequence[Message],
                stream: bool,
                options: Mapping[str, Any],
                **kwargs: Any,
            ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
                self.calls.append(list(messages))
                contents = (
                    [Content.from_function_call(call_id="call-1", name="remember", arguments="{}")]
                    if len(self.calls) == 1
                    else [Content.from_text("ok")]
                )

                async def updates() -> AsyncIterator[ChatResponseUpdate]:
                    yield ChatResponseUpdate(role="assistant", contents=contents)

                async def complete() -> ChatResponse:
                    return ChatResponse(messages=[Message("assistant", contents=contents)])

                return ResponseStream(updates(), finalizer=ChatResponse.from_updates) if stream else complete()

        client = HistoryClient()
        for message in ["first", "second"]:
            agent = Agent(client=client, tools=[remember], context_providers=[InMemoryHistoryProvider()])
            server = InvocationsHostServer(agent)
            with _request_context(session_id="session"):
                response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                    _make_request({"messages": message, "stream": stream})
                )
                assert await _success_text(response) == "ok"

        assert executed == ["called"]
        assert len(client.calls) == 3
        restored = [content for message in client.calls[-1] for content in message.contents]
        assert sum(content.type == "function_call" for content in restored) == 1
        assert sum(content.type == "function_result" for content in restored) == 1
        assert client.calls[-1][0].text == "first"
        assert client.calls[-1][-1].text == "second"

    async def test_custom_store_can_restore_a_different_session_id(self) -> None:
        store = _mock_session_store()
        store.get = AsyncMock(return_value=AgentSession(session_id="different"))
        store.set = AsyncMock()
        agent = _make_agent(response_text="ok")
        server = InvocationsHostServer(agent, agent_session_store_provider=_SessionStoreProvider(store))
        with _request_context(session_id="session"):
            await server._handle_invoke(_make_request({"messages": "hello"}))  # pyright: ignore[reportPrivateUsage]
        assert agent.calls[0]["session"].session_id == "different"
        store.set.assert_awaited_once()
        assert store.get.call_args.args == ("session",)
        assert store.set.call_args.args[0] == "session"

    async def test_unconsumed_stream_and_invalid_input_do_not_access_storage(self) -> None:
        store = _mock_session_store()
        provider = _SessionStoreProvider(store)
        agent = _make_agent(stream_texts=["hello"])
        server = InvocationsHostServer(agent, agent_session_store_provider=provider)
        with _request_context(session_id="session"):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello", "stream": True})
            )
            invalid = await server._handle_invoke(_make_request({}))  # pyright: ignore[reportPrivateUsage]
        assert invalid.status_code == 400
        assert isinstance(response, StreamingResponse)
        await cast(Any, response.body_iterator).aclose()
        assert provider.contexts == []
        assert agent.calls == []

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("failure", ["load", "save", "run", "run_and_save"])
    async def test_storage_and_agent_errors_are_not_successful_responses(
        self, stream: bool, failure: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = _mock_session_store()
        store.get = (
            AsyncMock(side_effect=ValueError("load failed")) if failure == "load" else AsyncMock(return_value=None)
        )
        store.set = AsyncMock(side_effect=ValueError("save failed")) if "save" in failure else AsyncMock()

        def update_session(session: AgentSession) -> None:
            session.state["turn"] = 1
            if "run" in failure:
                raise ValueError("run failed")

        agent = _make_agent(response_text="ok", stream_texts=["ok"], update_session=update_session)
        server = InvocationsHostServer(agent, agent_session_store_provider=_SessionStoreProvider(store))
        with _request_context(session_id="session"):
            result = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello", "stream": stream})
            )
            if isinstance(result, StreamingResponse):
                events = _parse_sse_events(await _collect_stream(result))
                assert events[-1] == (
                    "error",
                    {"message": "Agent invocation failed.", "code": "invocation_failed", "status": 500},
                )
                assert not any(event == "done" for event, _ in events)
                assert [event for event, _ in events[:-1]] == (["delta"] if failure == "save" else [])
            else:
                assert result.status_code == 500
                assert json.loads(bytes(result.body)) == {
                    "error": {"message": "Agent invocation failed.", "code": "invocation_failed", "status": 500}
                }

        if failure == "load":
            assert agent.calls == []
            store.set.assert_not_awaited()
            assert "Failed to load invocation session" in caplog.text
        else:
            assert store.set.await_args is not None
            assert store.set.await_args.args[1].state == {"turn": 1}
        if "save" in failure:
            assert "Failed to persist invocation session" in caplog.text

    @pytest.mark.parametrize("fail_save", [False, True])
    async def test_cancellation_preserves_state_and_cancellation_signal(
        self, fail_save: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        entered = asyncio.Event()
        store = _mock_session_store()
        store.set = AsyncMock(side_effect=ValueError("save failed")) if fail_save else AsyncMock()

        class WaitingAgent(_FakeAgent):
            def run(
                self, messages: Any = None, *, stream: bool = False, session: AgentSession | None = None, **kwargs: Any
            ) -> Any:
                async def complete() -> AgentResponse:
                    assert session is not None
                    session.state["started"] = True
                    entered.set()
                    await asyncio.Event().wait()
                    return AgentResponse()

                return complete()

        server = InvocationsHostServer(WaitingAgent(), agent_session_store_provider=_SessionStoreProvider(store))
        with _request_context(session_id="session"):
            task = asyncio.create_task(
                server._handle_invoke(_make_request({"messages": "hello"}))  # pyright: ignore[reportPrivateUsage]
            )
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert store.set.await_args is not None
        assert store.set.await_args.args[1].state == {"started": True}
        if fail_save:
            assert "Failed to persist invocation session" in caplog.text


# region Initialization


class TestInit:
    def test_accepts_supports_agent_run(self) -> None:
        server = InvocationsHostServer(_make_agent(response_text="hi"))
        assert server._agent_source is not None  # pyright: ignore[reportPrivateUsage]

    async def test_shutdown_closes_only_the_default_session_store_provider(self) -> None:
        calls: list[str] = []
        with patch.object(
            AgentSessionStoreProvider, "aclose", new=AsyncMock(side_effect=lambda: calls.append("close"))
        ):
            server = InvocationsHostServer(_make_agent(response_text="hi"))

            @server.shutdown_handler
            async def registered() -> None:
                calls.append("registered")

            await server._dispatch_shutdown()  # pyright: ignore[reportPrivateUsage]
            assert calls == ["registered", "close"]

            calls.clear()
            supplied = InvocationsHostServer(
                _make_agent(response_text="hi"), agent_session_store_provider=AgentSessionStoreProvider()
            )
            await supplied._dispatch_shutdown()  # pyright: ignore[reportPrivateUsage]
            assert calls == []

    def test_rejects_background_enabled_agent_defaults(self) -> None:
        agent = Agent[OpenAIChatOptions](client=_UnusedChatClient(), default_options={"background": True})
        with pytest.raises(ValueError, match="Invocations agent hosting does not support background execution"):
            InvocationsHostServer(agent)

    def test_allows_disabled_background_agent_default(self) -> None:
        agent = Agent[OpenAIChatOptions](
            client=_UnusedChatClient(), default_options={"background": False, "store": False}
        )
        server = InvocationsHostServer(agent)
        assert server._agent_source is agent  # pyright: ignore[reportPrivateUsage]

    @pytest.mark.parametrize("agent", [None, 42])
    def test_rejects_invalid_agent_source(self, agent: Any) -> None:
        with pytest.raises(TypeError, match="agent must be an agent instance or a callable"):
            InvocationsHostServer(agent)

    def test_rejects_agent_class_requiring_multiple_constructor_arguments(self) -> None:
        class InvalidAgent:
            def __init__(self, request: Request, dependency: object) -> None:
                pass

        with pytest.raises(TypeError, match="agent factory must accept the request"):
            InvocationsHostServer(cast(Any, InvalidAgent))

    def test_rejects_factory_requiring_multiple_arguments(self) -> None:
        def create_agent(request: Request, name: str) -> _FakeAgent:
            return _make_agent(response_text=name)

        with pytest.raises(TypeError, match="agent factory must accept the request"):
            InvocationsHostServer(cast(Any, create_agent))

    @pytest.mark.parametrize(
        ("parameter", "value", "error"),
        [
            ("parse_input", 42, "parse_input must be a callable"),
            ("extra_fields", "discard", "extra_fields"),
        ],
    )
    def test_rejects_invalid_configuration(self, parameter: str, value: Any, error: str) -> None:
        with pytest.raises((TypeError, ValueError), match=error):
            InvocationsHostServer(_make_agent(response_text="ok"), **{parameter: value})


# endregion


class TestWorkflowAgentRejection:
    def test_rejects_instance_before_sdk_construction(self) -> None:
        agent = _make_workflow_agent()
        with (
            patch("azure.ai.agentserver.invocations.InvocationAgentServerHost.__init__") as initialize,
            pytest.raises(TypeError, match="do not support WorkflowAgent"),
        ):
            InvocationsHostServer(agent)
        initialize.assert_not_called()

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("async_factory", [False, True])
    async def test_rejects_factory_result_before_dispatch(self, stream: bool, async_factory: bool) -> None:
        agent = _make_workflow_agent()

        def create(*, request: Request) -> WorkflowAgent:
            return agent

        async def create_async(*, request: Request) -> WorkflowAgent:
            return agent

        server = InvocationsHostServer(create_async if async_factory else create)
        with (
            patch.object(agent, "run") as run,
            _request_context(session_id="session"),
        ):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello", "stream": stream})
            )
            if stream:
                assert isinstance(response, StreamingResponse)
                body = await _collect_stream(response)
                assert "error" in body
                assert "done" not in body
            else:
                assert response.status_code == 500
            run.assert_not_called()


class TestBackgroundDefaults:
    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("async_factory", [False, True])
    async def test_rejects_factory_agent_background_default_before_dispatch(
        self, stream: bool, async_factory: bool
    ) -> None:
        agent = Agent[OpenAIChatOptions](client=_UnusedChatClient(), default_options={"background": True})
        factory_calls: list[str] = []
        provider = _SessionStoreProvider(_mock_session_store())

        def create_agent(*, request: Request) -> Agent[Any]:
            factory_calls.append("created")
            return agent

        async def create_agent_async(*, request: Request) -> Agent[Any]:
            factory_calls.append("created")
            return agent

        server = InvocationsHostServer(
            create_agent_async if async_factory else create_agent,
            agent_session_store_provider=provider,
        )
        with _request_context(session_id="background-default"), patch.object(agent, "run") as run:
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello", "stream": stream})
            )
            # The agent cannot run on this host: a setup error that names the setting to change.
            error = {
                "message": "Invocations agent hosting does not support background execution; "
                "remove `background=True` from the agent's default_options.",
                "code": "request_preparation_failed",
                "status": 500,
            }
            if stream:
                assert isinstance(response, StreamingResponse)
                assert _parse_sse_events(await _collect_stream(response)) == [("error", error)]
            else:
                assert response.status_code == 500
                assert json.loads(bytes(response.body)) == {"error": error}
            run.assert_not_called()

        assert factory_calls == ["created"]
        assert provider.contexts == []


class TestParsedRequests:
    async def test_parser_can_report_client_errors(self) -> None:
        def parse(_request: Request) -> ParsedHostedAgentRequest:
            raise InvalidHostedRequest("prompt must be a string")

        server = InvocationsHostServer(_make_agent(response_text="ok"), parse_input=parse)
        with _request_context(session_id="invalid"):
            response = await server._handle_invoke(_make_request({}))  # pyright: ignore[reportPrivateUsage]
        assert response.status_code == 400
        assert json.loads(bytes(response.body)) == {
            "error": {"message": "prompt must be a string", "code": "invalid_request", "status": 400}
        }

    async def test_parser_option_objects_keep_their_identity(self) -> None:
        lock = threading.Lock()
        agent = _make_agent(response_text="ok")
        server = InvocationsHostServer(
            agent, parse_input=lambda _: ParsedHostedAgentRequest(messages="hi", options=cast(Any, {"tools": [lock]}))
        )
        with _request_context(session_id="options"):
            response = await server._handle_invoke(_make_request({}))  # pyright: ignore[reportPrivateUsage]
        assert response.status_code == 200
        assert agent.calls[0]["options"]["tools"][0] is lock

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("async_parser", [False, True])
    async def test_custom_parser_options_are_copied_without_mutating_defaults(
        self, stream: bool, async_parser: bool
    ) -> None:
        source_options: OpenAIChatOptions = {"temperature": 0.8, "reasoning": {"effort": "high"}}
        agent = _make_agent(response_text="ok", stream_texts=["ok"])
        agent.default_options = {"store": False, "temperature": 0.2}
        request = _make_request({"prompt": "hello"})

        def turn(prompt: str) -> ParsedHostedAgentRequest[OpenAIChatOptions]:
            return ParsedHostedAgentRequest[OpenAIChatOptions](
                messages=[Message(role="user", contents=[Content.from_text(prompt)])],
                options=source_options,
                stream=stream,
            )

        def parse(incoming: Request) -> ParsedHostedAgentRequest[OpenAIChatOptions]:
            assert incoming is request
            return turn("hello")

        async def parse_async(incoming: Request) -> ParsedHostedAgentRequest[OpenAIChatOptions]:
            assert incoming is request
            return turn((await incoming.json())["prompt"])

        server = InvocationsHostServer(agent, parse_input=parse_async if async_parser else parse)
        with _request_context(session_id="parsed"):
            response = await server._handle_invoke(request)  # pyright: ignore[reportPrivateUsage]
            assert await _success_text(response) == "ok"

        assert agent.calls[0]["messages"][0].text == "hello"
        assert agent.calls[0]["stream"] is stream
        assert agent.calls[0]["options"] == source_options
        assert agent.calls[0]["options"] is not source_options
        assert agent.default_options == {"store": False, "temperature": 0.2}

    @pytest.mark.parametrize(
        ("messages", "expected"),
        [
            ("hello", "hello"),
            ({"type": "text", "text": "hello"}, "hello"),
            ({"role": "user", "contents": [{"type": "text", "text": "hello"}]}, "hello"),
            (["hello", {"role": "user", "contents": [{"type": "text", "text": "again"}]}], "hello again"),
        ],
    )
    async def test_default_parser_accepts_message_shapes(self, messages: Any, expected: str) -> None:
        agent = _make_agent(response_text="ok")
        server = InvocationsHostServer(agent)
        with _request_context(session_id="shapes"):
            response = await server._handle_invoke(_make_request({"messages": messages}))  # pyright: ignore[reportPrivateUsage]
            assert await _success_text(response) == "ok"

        received = normalize_messages(agent.calls[0]["messages"])
        assert " ".join(message.text for message in received) == expected
        assert all(message.role == "user" for message in received)
        assert agent.calls[0]["options"] is None

    async def test_default_parser_drops_message_and_content_metadata(self) -> None:
        agent = _make_agent(response_text="ok")
        server = InvocationsHostServer(agent)
        body = {
            "messages": {
                "role": "user",
                "author_name": "caller",
                "additional_properties": {"custom": "value"},
                "contents": [{"type": "text", "text": "hello", "additional_properties": {"custom": "value"}}],
            }
        }
        with _request_context(session_id="minimal"):
            response = await server._handle_invoke(_make_request(body))  # pyright: ignore[reportPrivateUsage]
        assert response.status_code == 200
        message = normalize_messages(agent.calls[0]["messages"])[0]
        assert message.text == "hello"
        assert message.author_name is None
        assert message.additional_properties == {}
        assert message.contents[0].additional_properties == {}

    @pytest.mark.parametrize(
        ("payload", "error"),
        [
            ([], "JSON object"),
            ({}, "messages is required"),
            ({"messages": None}, "messages must be"),
            ({"messages": []}, "messages must not be empty"),
            ({"messages": [42]}, "messages must be"),
            ({"messages": {"role": "system", "contents": ["hidden"]}}, "user role"),
            ({"messages": {"role": "user", "content": "hello"}}, "contents"),
            ({"messages": {"type": "function_result", "call_id": "x", "result": "y"}}, "text only"),
            ({"messages": "hello", "stream": "true"}, "stream"),
            ({"messages": "hello", "background": "yes"}, "background"),
            ({"messages": "hello", "background": True}, "does not support background"),
        ],
    )
    async def test_default_parser_rejects_invalid_payload_without_using_storage(self, payload: Any, error: str) -> None:
        agent = _make_agent(response_text="ok")
        provider = _SessionStoreProvider(_mock_session_store())
        server = InvocationsHostServer(agent, agent_session_store_provider=provider)
        request = _make_request(payload)
        with _request_context(session_id="invalid"):
            response = await server._handle_invoke(request)  # pyright: ignore[reportPrivateUsage]
        assert response.status_code == 400
        body = json.loads(bytes(response.body))["error"]
        assert error in body["message"]
        assert (body["code"], body["status"]) == ("invalid_request", 400)
        assert agent.calls == []
        assert provider.contexts == []

    async def test_custom_parser_background_is_rejected(self) -> None:
        agent = _make_agent(response_text="ok")
        server = InvocationsHostServer(
            agent,
            parse_input=lambda _request: ParsedHostedAgentRequest[OpenAIChatOptions](
                messages="hi", options={}, background=True
            ),
        )
        with _request_context(session_id="background"):
            response = await server._handle_invoke(_make_request({"messages": "hi"}))  # pyright: ignore[reportPrivateUsage]
        assert response.status_code == 400
        assert json.loads(bytes(response.body)) == {
            "error": {
                "message": "Invocations agent hosting does not support background execution.",
                "code": "invalid_request",
                "status": 400,
            }
        }
        assert agent.calls == []

    @pytest.mark.parametrize("stream", [False, True])
    async def test_custom_parser_background_option_is_rejected_before_the_agent_runs(self, stream: bool) -> None:
        agent = _make_agent(response_text="ok", stream_texts=["ok"])
        server = InvocationsHostServer(
            agent,
            parse_input=lambda _request: ParsedHostedAgentRequest[OpenAIChatOptions](
                messages="hi", options={"background": True}, stream=stream
            ),
        )
        with _request_context(session_id="background-option"):
            response = await server._handle_invoke(_make_request({"messages": "hi"}))  # pyright: ignore[reportPrivateUsage]
        assert response.status_code == 500
        error = json.loads(bytes(response.body))["error"]
        assert "Provider background cannot be enabled" in error["message"]
        assert "remove `background=True` from the parse_input options" in error["message"]
        assert (error["code"], error["status"]) == ("request_preparation_failed", 500)
        assert agent.calls == []

    @pytest.mark.parametrize("result", [None, "hello", {"messages": "hello"}])
    async def test_custom_parser_must_return_agent_turn(self, result: Any) -> None:
        agent = _make_agent(response_text="ok")
        server = InvocationsHostServer(agent, parse_input=lambda _request: result)
        with _request_context(session_id="invalid"):
            response = await server._handle_invoke(_make_request({"messages": "hi"}))  # pyright: ignore[reportPrivateUsage]
        # A wrong return type is the developer's mistake, not the caller's.
        assert response.status_code == 500
        assert json.loads(bytes(response.body)) == {
            "error": {
                "message": "parse_input must return ParsedHostedAgentRequest.",
                "code": "request_preparation_failed",
                "status": 500,
            }
        }
        assert agent.calls == []

    async def test_parser_failure_is_logged_but_not_exposed(self, caplog: pytest.LogCaptureFixture) -> None:
        def broken_parser(_request: Request) -> ParsedHostedAgentRequest:
            raise RuntimeError("internal parser secret")

        server = InvocationsHostServer(_make_agent(response_text="ok"), parse_input=broken_parser)
        with _request_context(session_id="invalid"):
            response = await server._handle_invoke(_make_request({"messages": "hi"}))  # pyright: ignore[reportPrivateUsage]
        assert response.status_code == 500
        assert json.loads(bytes(response.body)) == {
            "error": {
                "message": "Failed to prepare invocation request.",
                "code": "request_preparation_failed",
                "status": 500,
            }
        }
        assert "internal parser secret" not in caplog.text
        assert "error_type=RuntimeError" in caplog.text

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("policy", ["ignore", "warn", "error"])
    async def test_default_parser_never_forwards_extra_fields(
        self, policy: Literal["ignore", "warn", "error"], stream: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        agent = _make_agent(response_text="ok", stream_texts=["ok"])
        provider = _SessionStoreProvider(_mock_session_store())
        server = InvocationsHostServer(agent, agent_session_store_provider=provider, extra_fields=policy)
        payload = {
            "messages": "hello",
            "stream": stream,
            "temperature": 0.5,
            "options": {"additional_function_arguments": {"user_id": "forged"}},
        }
        with _request_context(session_id="extra-fields"):
            response = await server._handle_invoke(_make_request(payload))  # pyright: ignore[reportPrivateUsage]
            if policy == "error":
                assert response.status_code == 400
                assert not isinstance(response, StreamingResponse)
                assert json.loads(bytes(response.body)) == {
                    "error": {
                        "message": "These Invocations request fields are not allowed by the default input parser: "
                        "options, temperature. Supply parse_input to consume them.",
                        "code": "invalid_request",
                        "status": 400,
                    }
                }
                assert agent.calls == []
                assert provider.contexts == []
            else:
                assert await _success_text(response) == "ok"
                assert agent.calls[-1]["options"] is None

        warned = "These Invocations request fields are not allowed by the default input parser: options, temperature."
        assert (warned in caplog.text) is (policy == "warn")

    @pytest.mark.parametrize("stream", [False, True])
    async def test_parser_options_are_forwarded_without_key_inspection(self, stream: bool) -> None:
        agent = _make_agent(response_text="ok", stream_texts=["ok"])
        options = {"store": True, "extra_body": {"custom_setting": "value"}, "tools": []}
        server = InvocationsHostServer(
            agent,
            parse_input=lambda _request: ParsedHostedAgentRequest(
                messages="hi", options=cast(Any, options), stream=stream
            ),
        )
        with _request_context(session_id="parser-owned-options"):
            response = await server._handle_invoke(_make_request({"messages": "hi"}))  # pyright: ignore[reportPrivateUsage]
            assert await _success_text(response) == "ok"

        assert agent.calls[0]["options"] == options

    @pytest.mark.parametrize("stream", [False, True])
    async def test_agent_without_run_options_rejects_parser_options(self, stream: bool) -> None:
        agent = _NoOptionsAgent()
        server = InvocationsHostServer(
            agent,
            parse_input=lambda _request: ParsedHostedAgentRequest[OpenAIChatOptions](
                messages="hello", options={"temperature": 0.8}, stream=stream
            ),
        )
        with _request_context(session_id="unsupported"):
            response = await server._handle_invoke(_make_request({"messages": "hello"}))  # pyright: ignore[reportPrivateUsage]
            if stream:
                assert isinstance(response, StreamingResponse)
                assert _parse_sse_events(await _collect_stream(response)) == [
                    ("error", {"message": "Agent invocation failed.", "code": "invocation_failed", "status": 500})
                ]
            else:
                assert response.status_code == 500
                assert json.loads(bytes(response.body)) == {
                    "error": {"message": "Agent invocation failed.", "code": "invocation_failed", "status": 500}
                }
        assert agent.calls == []

    async def test_factory_options_failure_is_framed_before_first_delta(self) -> None:
        provider = _SessionStoreProvider(_mock_session_store())
        server = InvocationsHostServer(
            lambda request: _NoOptionsAgent(),
            agent_session_store_provider=provider,
            parse_input=lambda _request: ParsedHostedAgentRequest[OpenAIChatOptions](
                messages="hi", options={"temperature": 0.8}, stream=True
            ),
        )
        with _request_context(session_id="factory-options"):
            response = await server._handle_invoke(_make_request({"messages": "hi"}))  # pyright: ignore[reportPrivateUsage]
            assert isinstance(response, StreamingResponse)
            assert _parse_sse_events(await _collect_stream(response)) == [
                (
                    "error",
                    {
                        "message": "Agent invocation failed.",
                        "code": "invocation_failed",
                        "status": 500,
                    },
                )
            ]
        assert len(provider.contexts) == 1


_SESSION_LOCKED = {
    "error": {
        "message": "Another request is currently operating on this session. Please retry in a few seconds.",
        "code": "conversation_locked",
        "status": 400,
    }
}


class TestBusySessions:
    @pytest.mark.parametrize("second_stream", [False, True])
    @pytest.mark.parametrize("stream", [False, True])
    async def test_second_request_for_a_busy_session_is_rejected_at_once(
        self, stream: bool, second_stream: bool
    ) -> None:
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        started: list[int] = []
        store = SessionStore()

        class CountingAgent(_FakeAgent):
            def run(
                self,
                messages: Any = None,
                *,
                stream: bool = False,
                session: AgentSession | None = None,
                **kwargs: Any,
            ) -> Any:
                assert session is not None

                async def run_once() -> AgentResponse:
                    turn = session.state.get("turn", 0) + 1
                    started.append(turn)
                    if turn == 1:
                        first_started.set()
                        await release_first.wait()
                    session.state["turn"] = turn
                    return AgentResponse(messages=[Message("assistant", str(turn))])

                async def updates() -> AsyncIterator[AgentResponseUpdate]:
                    turn = session.state.get("turn", 0) + 1
                    started.append(turn)
                    if turn == 1:
                        first_started.set()
                        await release_first.wait()
                    session.state["turn"] = turn
                    yield AgentResponseUpdate(contents=[Content.from_text(str(turn))])

                return updates() if stream else run_once()

        server = InvocationsHostServer(CountingAgent(), agent_session_store_provider=_SessionStoreProvider(store))

        async def invoke(*, session_id: str = "busy", stream: bool = stream) -> Response:
            with _request_context(session_id=session_id):
                return await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                    _make_request({"messages": "next", "stream": stream})
                )

        async def run_first() -> str:
            return await _success_text(await invoke())

        first = asyncio.create_task(run_first())
        try:
            await asyncio.wait_for(first_started.wait(), timeout=5)

            # The second request does not wait and does not run the agent. It is JSON, also for a stream request.
            rejected = await asyncio.wait_for(invoke(stream=second_stream), timeout=5)
            assert rejected.status_code == 400
            assert not isinstance(rejected, StreamingResponse)
            assert json.loads(bytes(rejected.body)) == _SESSION_LOCKED
            assert started == [1]

            release_first.set()
            assert await asyncio.wait_for(first, timeout=5) == "1"
            # The session is free again: the rejected request can be sent again and sees the first turn's state.
            assert await _success_text(await invoke()) == "2"
            assert started == [1, 2]
            saved = await store.get("busy")
            assert saved is not None
            assert saved.state == {"turn": 2}
        finally:
            release_first.set()
            if not first.done():
                first.cancel()
            await asyncio.gather(first, return_exceptions=True)

    async def test_sessions_do_not_block_each_other(self) -> None:
        release = asyncio.Event()
        started = asyncio.Event()

        class WaitingAgent(_FakeAgent):
            def run(
                self, messages: Any = None, *, stream: bool = False, session: AgentSession | None = None, **kwargs: Any
            ) -> Any:
                async def run_once() -> AgentResponse:
                    if messages == "wait":
                        started.set()
                        await release.wait()
                    return AgentResponse(messages=[Message("assistant", "ok")])

                return run_once()

        server = InvocationsHostServer(
            WaitingAgent(), agent_session_store_provider=_SessionStoreProvider(SessionStore())
        )

        async def invoke(session_id: str, message: str) -> Response:
            with _request_context(session_id=session_id):
                return await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                    _make_request({"messages": message})
                )

        waiting = asyncio.create_task(invoke("session-a", "wait"))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            other = await asyncio.wait_for(invoke("session-b", "go"), timeout=5)
            assert await _success_text(other) == "ok"
        finally:
            release.set()
            await asyncio.wait_for(waiting, timeout=5)

    async def test_session_stays_busy_until_a_disconnected_stream_saved_its_partial_state(self) -> None:
        save_started = asyncio.Event()
        release_save = asyncio.Event()

        class BlockingStore(SessionStore):
            def __init__(self) -> None:
                super().__init__()
                self.saves = 0

            async def set(self, session_id: str, session: AgentSession) -> None:
                self.saves += 1
                if self.saves == 1:
                    save_started.set()
                    await release_save.wait()
                await super().set(session_id, session)

        def increment(session: AgentSession) -> None:
            session.state["turn"] = session.state.get("turn", 0) + 1

        store = BlockingStore()
        agent = _make_agent(response_text="ok", stream_texts=["partial"], update_session=increment)
        server = InvocationsHostServer(agent, agent_session_store_provider=_SessionStoreProvider(store))

        async def invoke_next() -> Response:
            with _request_context(session_id="disconnected"):
                return await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                    _make_request({"messages": "next"})
                )

        with _request_context(session_id="disconnected"):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "first", "stream": True})
            )
        assert isinstance(response, StreamingResponse)
        iterator = cast(Any, response.body_iterator)
        assert _parse_sse_events(await anext(iterator)) == [("delta", {"text": "partial"})]
        closing = asyncio.create_task(iterator.aclose())
        try:
            await asyncio.wait_for(save_started.wait(), timeout=5)
            # The interrupted turn still writes its state, so a new turn would read the state before it.
            rejected = await asyncio.wait_for(invoke_next(), timeout=5)
            assert rejected.status_code == 400
            assert json.loads(bytes(rejected.body)) == _SESSION_LOCKED
            assert len(agent.calls) == 1
            release_save.set()
            await asyncio.wait_for(closing, timeout=5)
            assert await _success_text(await invoke_next()) == "ok"
            assert agent.calls[-1]["session"].state == {"turn": 2}
        finally:
            release_save.set()
            if not closing.done():
                closing.cancel()
            await asyncio.gather(closing, return_exceptions=True)

    async def test_stream_that_is_never_sent_frees_its_session(self) -> None:
        agent = _make_agent(response_text="ok", stream_texts=["ok"])
        server = InvocationsHostServer(agent, agent_session_store_provider=_SessionStoreProvider(SessionStore()))

        async def invoke(*, stream: bool) -> Response:
            with _request_context(session_id="abandoned"):
                return await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                    _make_request({"messages": "hello", "stream": stream})
                )

        abandoned = await invoke(stream=True)
        assert isinstance(abandoned, StreamingResponse)
        assert (await invoke(stream=False)).status_code == 400
        # The server dropped the response before it sent a byte, so no generator code ever runs for it.
        del abandoned
        gc.collect()

        assert await _success_text(await invoke(stream=False)) == "ok"
        assert agent.calls and len(agent.calls) == 1

    async def test_http_route_restores_session_across_hosts_and_factory_agents(self) -> None:
        store = SessionStore()
        agents: list[_FakeAgent] = []

        def increment(session: AgentSession) -> None:
            session.state["turn"] = session.state.get("turn", 0) + 1

        def create_agent(*, request: Request) -> _FakeAgent:
            agent = _make_agent(response_text="ok", stream_texts=["ok"], update_session=increment)
            agents.append(agent)
            return agent

        session_id = f"asgi-{uuid.uuid4().hex}"
        hosts = [
            InvocationsHostServer(create_agent, agent_session_store_provider=_SessionStoreProvider(store)),
            InvocationsHostServer(create_agent, agent_session_store_provider=_SessionStoreProvider(store)),
        ]
        for index, host in enumerate(hosts):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=host), base_url="http://test") as client:
                response = await client.post(
                    "/invocations",
                    params={"agent_session_id": session_id},
                    json={"messages": f"turn-{index + 1}"},
                )
            assert response.status_code == 200
            assert response.json() == {"response": "ok"}
            assert response.headers["x-agent-session-id"] == session_id
            assert agents[-1].calls[0]["session"].state == {"turn": index + 1}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hosts[1]), base_url="http://test") as client:
            streamed = await client.post(
                "/invocations",
                params={"agent_session_id": session_id},
                json={"messages": "turn-3", "stream": True},
            )
        assert streamed.status_code == 200
        assert _parse_sse_events(streamed.text) == [
            ("delta", {"text": "ok"}),
            ("done", {"session_id": session_id}),
        ]
        assert agents[-1].calls[0]["session"].state == {"turn": 3}
        assert len(agents) == 3
        saved = await store.get(session_id)
        assert saved is not None
        assert saved.state == {"turn": 3}


class TestStreamingFailuresAndCompatibility:
    async def test_completed_response_stream_finalizes_on_released_core_without_close(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = SessionStore()

        class FinalizingAgent(_FakeAgent):
            def run(
                self, messages: Any = None, *, stream: bool = False, session: AgentSession | None = None, **kwargs: Any
            ) -> Any:
                assert session is not None
                session.state["started"] = True

                async def updates() -> AsyncIterator[AgentResponseUpdate]:
                    yield AgentResponseUpdate(contents=[Content.from_text("ready")], role="assistant")

                def record_finalization(response: AgentResponse[Any]) -> None:
                    session.state["finalized"] = True

                return ResponseStream(
                    updates(),
                    finalizer=AgentResponse.from_updates,
                    result_hooks=[record_finalization],
                )

        monkeypatch.delattr(ResponseStream, "close")
        server = InvocationsHostServer(FinalizingAgent(), agent_session_store_provider=_SessionStoreProvider(store))
        with _request_context(session_id="finalize"):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello", "stream": True})
            )
            assert await _success_text(response) == "ready"

        persisted = await store.get("finalize")
        assert persisted is not None
        assert persisted.state == {"started": True, "finalized": True}

    @pytest.mark.parametrize("emit_delta", [False, True])
    async def test_provider_stream_failure_is_framed_and_persists_safe_state(
        self, emit_delta: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = SessionStore()

        class FailingAgent(_FakeAgent):
            def run(
                self, messages: Any = None, *, stream: bool = False, session: AgentSession | None = None, **kwargs: Any
            ) -> Any:
                async def updates() -> AsyncIterator[AgentResponseUpdate]:
                    assert session is not None
                    session.state["partial"] = True
                    if emit_delta:
                        yield AgentResponseUpdate(contents=[Content.from_text("partial")])
                    raise ValueError("private provider details")

                return updates()

        server = InvocationsHostServer(FailingAgent(), agent_session_store_provider=_SessionStoreProvider(store))
        with _request_context(session_id="partial"):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello", "stream": True})
            )
            assert isinstance(response, StreamingResponse)
            body = await _collect_stream(response)

        events = _parse_sse_events(body)
        assert events == ([("delta", {"text": "partial"})] if emit_delta else []) + [
            ("error", {"message": "Agent invocation failed.", "code": "invocation_failed", "status": 500})
        ]
        assert "private provider details" not in body
        assert "private provider details" not in caplog.text
        assert "Invocations agent stream failed (error_type=ValueError)." in caplog.text
        persisted = await store.get("partial")
        assert persisted is not None
        assert persisted.state == {"partial": True}

    @pytest.mark.parametrize("sensitive_data", [False, True])
    async def test_factory_failure_before_first_sse_event_is_sanitized(
        self, sensitive_data: bool, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(OBSERVABILITY_SETTINGS, "enable_instrumentation", sensitive_data)
        monkeypatch.setattr(OBSERVABILITY_SETTINGS, "enable_sensitive_data", sensitive_data)

        async def unavailable_agent(*, request: Request) -> _FakeAgent:
            raise RuntimeError("secret agent initialization failure")

        provider = _SessionStoreProvider(_mock_session_store())
        server = InvocationsHostServer(unavailable_agent, agent_session_store_provider=provider)
        with _request_context(session_id="factory-failure"):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello", "stream": True})
            )
            assert isinstance(response, StreamingResponse)
            assert _parse_sse_events(await _collect_stream(response)) == [
                (
                    "error",
                    {
                        "message": "Failed to prepare invocation request.",
                        "code": "request_preparation_failed",
                        "status": 500,
                    },
                )
            ]
        assert "Invocations agent stream failed (error_type=RuntimeError)." in caplog.text
        # Exception text and tracebacks can echo request detail, so they follow the sensitive-data setting.
        assert ("secret agent initialization failure" in caplog.text) is sensitive_data
        assert provider.contexts == []

    async def test_http_stream_failure_before_first_delta_is_an_error_event(self) -> None:
        async def unavailable_agent(*, request: Request) -> _FakeAgent:
            raise RuntimeError("private factory details")

        server = InvocationsHostServer(unavailable_agent)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
            response = await client.post(
                "/invocations",
                params={"agent_session_id": f"failure-{uuid.uuid4().hex}"},
                json={"messages": "hello", "stream": True},
            )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert _parse_sse_events(response.text) == [
            (
                "error",
                {
                    "message": "Failed to prepare invocation request.",
                    "code": "request_preparation_failed",
                    "status": 500,
                },
            )
        ]
        assert "private factory details" not in response.text

    async def test_cross_task_stream_close_restores_context_and_saves_session(self) -> None:
        store = SessionStore()

        class ContextAgent(_FakeAgent):
            def run(
                self, messages: Any = None, *, stream: bool = False, session: AgentSession | None = None, **kwargs: Any
            ) -> Any:
                async def updates() -> AsyncIterator[AgentResponseUpdate]:
                    assert session is not None
                    assert get_request_context().session_id == "cross-task"
                    session.state["started"] = True
                    try:
                        yield AgentResponseUpdate(contents=[Content.from_text("first")])
                    finally:
                        assert get_request_context().session_id == "cross-task"
                        session.state["closed"] = True

                return updates()

        server = InvocationsHostServer(ContextAgent(), agent_session_store_provider=_SessionStoreProvider(store))
        with _request_context(session_id="cross-task"):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello", "stream": True})
            )
        assert isinstance(response, StreamingResponse)
        previous_id = get_request_context().session_id
        iterator = cast(Any, response.body_iterator)
        assert _parse_sse_events(await anext(iterator)) == [("delta", {"text": "first"})]
        assert get_request_context().session_id == previous_id
        await asyncio.create_task(iterator.aclose())
        assert get_request_context().session_id == previous_id
        persisted = await store.get("cross-task")
        assert persisted is not None
        assert persisted.state == {"started": True, "closed": True}

    async def test_finalizer_failure_after_delta_never_emits_done(self) -> None:
        store = SessionStore()

        class FailingFinalizerAgent(_FakeAgent):
            def run(
                self, messages: Any = None, *, stream: bool = False, session: AgentSession | None = None, **kwargs: Any
            ) -> Any:
                async def updates() -> AsyncIterator[AgentResponseUpdate]:
                    assert session is not None
                    session.state["partial"] = True
                    yield AgentResponseUpdate(contents=[Content.from_text("one")], role="assistant")

                def fail_finalization(_updates: Sequence[AgentResponseUpdate]) -> AgentResponse:
                    raise RuntimeError("private finalizer details")

                return ResponseStream(updates(), finalizer=fail_finalization)

        server = InvocationsHostServer(
            FailingFinalizerAgent(), agent_session_store_provider=_SessionStoreProvider(store)
        )
        with _request_context(session_id="finalizer-failure"):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello", "stream": True})
            )
            assert isinstance(response, StreamingResponse)
            events = _parse_sse_events(await _collect_stream(response))
        assert events == [
            ("delta", {"text": "one"}),
            ("error", {"message": "Agent invocation failed.", "code": "invocation_failed", "status": 500}),
        ]
        persisted = await store.get("finalizer-failure")
        assert persisted is not None
        assert persisted.state == {"partial": True}

    async def test_save_failure_after_delta_does_not_report_success(self, caplog: pytest.LogCaptureFixture) -> None:
        store = _mock_session_store()
        store.set.side_effect = RuntimeError("private write failure")
        server = InvocationsHostServer(
            _make_agent(stream_texts=["one"]), agent_session_store_provider=_SessionStoreProvider(store)
        )
        with _request_context(session_id="save-failure"):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello", "stream": True})
            )
            assert isinstance(response, StreamingResponse)
            events = _parse_sse_events(await _collect_stream(response))
        assert events == [
            ("delta", {"text": "one"}),
            ("error", {"message": "Agent invocation failed.", "code": "invocation_failed", "status": 500}),
        ]
        assert "private write failure" not in caplog.text
        assert "Failed to persist invocation session (error_type=RuntimeError)." in caplog.text

    @pytest.mark.parametrize("stream", [False, True])
    async def test_custom_store_conflict_is_reported_as_a_session_conflict(self, stream: bool) -> None:
        store = _mock_session_store()
        store.set.side_effect = AgentSessionConflictError("a custom store's private conflict detail")
        server = InvocationsHostServer(
            _make_agent(response_text="ok", stream_texts=["ok"]),
            agent_session_store_provider=_SessionStoreProvider(store),
        )
        with _request_context(session_id="custom-conflict"):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello", "stream": stream})
            )
            body = (
                await _collect_stream(response)
                if isinstance(response, StreamingResponse)
                else bytes(response.body).decode()
            )
        assert "session_conflict" in body if stream else response.status_code == 409
        assert "Another request advanced this agent session; reload before retrying." in body
        assert "private conflict detail" not in body

    async def test_invalid_json_uses_client_status_on_actual_http_route(self) -> None:
        agent = _make_agent(response_text="ok")
        server = InvocationsHostServer(agent)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
            response = await client.post(
                "/invocations",
                params={"agent_session_id": f"invalid-{uuid.uuid4().hex}"},
                content=b'{"messages":',
                headers={"content-type": "application/json"},
            )
        assert response.status_code == 400
        assert response.headers["content-type"] == "application/json"
        assert "error" in response.json()
        assert agent.calls == []


# endregion


# region Partition key


class TestPartitionKey:
    def test_local_returns_session_id(self) -> None:
        server = InvocationsHostServer(_make_agent(response_text="hi"))
        with _request_context(session_id="sess-1"):
            assert invocation_partition_key(server.config) == "sess-1"

    def test_local_missing_session_id_raises(self) -> None:
        server = InvocationsHostServer(_make_agent(response_text="hi"))
        with _request_context(), pytest.raises(RuntimeError, match="missing session_id"):
            invocation_partition_key(server.config)

    def test_local_ignores_user_id(self) -> None:
        server = InvocationsHostServer(_make_agent(response_text="hi"))
        with _request_context(session_id="sess-1", user_id="user-1"):
            assert invocation_partition_key(server.config) == "sess-1"

    @pytest.mark.parametrize("user_id", [None, ""])
    def test_hosted_requires_user_id(self, user_id: str | None) -> None:
        server = InvocationsHostServer(_make_agent(response_text="hi"))
        server.config.is_hosted = True
        server.config.session_id = "sess-1"
        with (
            _request_context(call_id="call-1", session_id="sess-1", user_id=user_id),
            pytest.raises(RuntimeError, match="missing user_id"),
        ):
            invocation_partition_key(server.config)

    def test_hosted_returns_composite_key(self) -> None:
        server = InvocationsHostServer(_make_agent(response_text="hi"))
        server.config.is_hosted = True
        server.config.session_id = "sess-1"
        with _request_context(call_id="call-1", session_id="sess-1", user_id="user-1"):
            assert invocation_partition_key(server.config) == ("sess-1", "user-1")

    def test_hosted_uses_platform_session_when_context_omits_it(self) -> None:
        server = InvocationsHostServer(_make_agent(response_text="hi"))
        server.config.is_hosted = True
        server.config.session_id = "sess-1"
        with _request_context(call_id="call-1", user_id="user-1"):
            assert invocation_partition_key(server.config) == ("sess-1", "user-1")

    def test_hosted_rejects_a_different_request_session(self) -> None:
        server = InvocationsHostServer(_make_agent(response_text="hi"))
        server.config.is_hosted = True
        server.config.session_id = "sess-1"
        with (
            _request_context(call_id="call-1", session_id="caller-session", user_id="user-1"),
            pytest.raises(RuntimeError, match="does not match"),
        ):
            invocation_partition_key(server.config)

    def test_hosted_requires_platform_call_id(self) -> None:
        server = InvocationsHostServer(_make_agent(response_text="hi"))
        server.config.is_hosted = True
        server.config.session_id = "sess-1"
        with (
            _request_context(session_id="sess-1", user_id="user-1"),
            pytest.raises(RuntimeError, match="trusted user ID and call ID"),
        ):
            invocation_partition_key(server.config)

    async def test_hosted_keys_and_session_ids_preserve_identifier_values(self) -> None:
        agent = _make_agent(response_text="hi")
        server = InvocationsHostServer(agent)
        server.config.is_hosted = True
        identifiers = ["part", "part:part", "part,part", "[part]", 'part"\\', "part\n\t", "\u00e9", r"\u00e9", " part "]
        keys: set[tuple[str, str]] = set()
        request = _make_request({"messages": "Hi"})

        for session_id, user_id in product(identifiers, repeat=2):
            server.config.session_id = session_id
            with _request_context(call_id="call-1", session_id=session_id, user_id=user_id):
                key = invocation_partition_key(server.config)
                response = await server._handle_invoke(request)  # pyright: ignore[reportPrivateUsage]

            assert isinstance(key, tuple)
            assert key == (session_id, user_id)
            assert key not in keys
            keys.add(key)
            assert response.status_code == 200
            session = agent.calls[-1]["session"]
            assert isinstance(session, AgentSession)
            expected_id = json.dumps([session_id, user_id], separators=(",", ":"))
            assert session.session_id == expected_id
            assert session.to_dict()["session_id"] == expected_id


# endregion


# region Handle invoke


class TestHandleInvoke:
    async def test_sdk_routes_explicit_query_but_not_generated_session_without_env(self) -> None:
        agent = _make_agent(response_text="ok")
        server = InvocationsHostServer(agent)
        server.config.is_hosted = True
        server.config.session_id = ""
        headers = {"x-agent-user-id": "user-1", "x-agent-foundry-call-id": "call-1"}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
            routed = await client.post(
                "/invocations",
                params={"agent_session_id": "sandbox-1"},
                json={"messages": "hello"},
                headers=headers,
            )
            generated = await client.post("/invocations", json={"messages": "hello"}, headers=headers)
            ambiguous = await client.post(
                "/invocations",
                params=[("agent_session_id", "sandbox-1"), ("agent_session_id", "sandbox-2")],
                json={"messages": "hello"},
                headers=headers,
            )

        assert routed.status_code == 200
        assert routed.headers["x-agent-session-id"] == "sandbox-1"
        assert agent.calls[0]["session"].session_id == '["sandbox-1","user-1"]'
        assert generated.status_code == 500
        assert "explicit routed agent_session_id query parameter" in generated.text
        assert ambiguous.status_code == 500
        assert "exactly one agent_session_id" in ambiguous.text
        assert len(agent.calls) == 1

    async def test_sdk_local_request_without_session_query_keeps_single_user_fallback(self) -> None:
        agent = _make_agent(response_text="ok")
        server = InvocationsHostServer(agent)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
            result = await client.post("/invocations", json={"messages": "hello"})
        assert result.status_code == 200
        assert agent.calls[0]["session"].session_id == result.headers["x-agent-session-id"]

    @pytest.mark.parametrize("stream", [False, True])
    async def test_hosted_routed_query_works_without_configured_session(self, stream: bool) -> None:
        agent = _make_agent(response_text="ok", stream_texts=["ok"])
        server = InvocationsHostServer(agent)
        server.config.is_hosted = True
        server.config.session_id = ""
        request = _make_request({"messages": "hello", "stream": stream}, agent_session_id="sandbox-1")

        with _request_context(call_id="call-1", user_id="user-1", session_id="sandbox-1"):
            response = await server._handle_invoke(request)  # pyright: ignore[reportPrivateUsage]
            assert await _success_text(response) == "ok"

        assert agent.calls[0]["session"].session_id == '["sandbox-1","user-1"]'

    @pytest.mark.parametrize("stream", [False, True])
    async def test_hosted_routed_stream_captures_request_context(self, stream: bool) -> None:
        store = _mock_session_store()
        provider = _SessionStoreProvider(store)
        server = InvocationsHostServer(
            _make_agent(response_text="ok", stream_texts=["ok"]), agent_session_store_provider=provider
        )
        server.config.is_hosted = True
        server.config.session_id = ""
        request = _make_request({"messages": "hello", "stream": stream}, agent_session_id="sandbox-1")

        with _request_context(call_id="call-1", user_id="user-1", session_id="sandbox-1"):
            context = get_request_context()
            response = await server._handle_invoke(request)  # pyright: ignore[reportPrivateUsage]
        if isinstance(response, StreamingResponse):
            assert provider.contexts == []
        assert await _success_text(response) == "ok"

        assert provider.contexts == [context]
        store.set.assert_awaited_once()

    @pytest.mark.parametrize(
        ("configured_id", "context_id", "query_id", "body", "call_id", "error"),
        [
            ("", "generated-id", None, {}, "call-1", "explicit routed agent_session_id query parameter"),
            ("", "generated-id", None, {"agent_session_id": "sandbox-1"}, "call-1", "explicit routed agent_session_id"),
            ("", "sandbox-1", "", {}, "call-1", "explicit routed agent_session_id"),
            ("", "sandbox-1", "other-sandbox", {}, "call-1", "matching the request context"),
            ("", "sandbox-1", "sandbox-1", {}, None, "trusted user ID and call ID"),
            ("sandbox-1", "sandbox-1", "other-sandbox", {}, "call-1", "does not match"),
        ],
    )
    async def test_hosted_invocation_rejects_unverified_route_before_storage(
        self,
        configured_id: str,
        context_id: str,
        query_id: str | None,
        body: dict[str, Any],
        call_id: str | None,
        error: str,
    ) -> None:
        agent = _make_agent(response_text="ok")
        store = _mock_session_store()
        provider = _SessionStoreProvider(store)
        server = InvocationsHostServer(agent, agent_session_store_provider=provider)
        server.config.is_hosted = True
        server.config.session_id = configured_id
        with _request_context(call_id=call_id, user_id="user-1", session_id=context_id):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello", **body}, agent_session_id=query_id)
            )
        assert response.status_code == 500
        assert error in bytes(response.body).decode()
        assert agent.calls == []
        assert provider.contexts == []

    async def test_hosted_invocation_matching_config_and_query_succeeds(self) -> None:
        agent = _make_agent(response_text="ok")
        server = InvocationsHostServer(agent)
        server.config.is_hosted = True
        server.config.session_id = "sandbox-1"
        with _request_context(call_id="call-1", user_id="user-1", session_id="sandbox-1"):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "hello"}, agent_session_id="sandbox-1")
            )
        assert response.status_code == 200
        assert agent.calls[0]["session"].session_id == '["sandbox-1","user-1"]'

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("initially_stored", [False, True])
    async def test_overlapping_hosted_invocations_do_not_overwrite_state(
        self, stream: bool, initially_stored: bool
    ) -> None:
        sandbox_id = "concurrent-sandbox"
        user_id = "user-1"
        if initially_stored:
            initial = InvocationsHostServer(_make_agent(response_text="ok"))
            initial.config.is_hosted = True
            initial.config.session_id = ""
            with _request_context(call_id="call-0", user_id=user_id, session_id=sandbox_id):
                await initial._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                    _make_request({"messages": "seed"}, agent_session_id=sandbox_id)
                )

        started = [asyncio.Event(), asyncio.Event()]
        released = [asyncio.Event(), asyncio.Event()]

        class PausingAgent(_FakeAgent):
            def __init__(self, index: int) -> None:
                super().__init__()
                self.index = index

            def run(
                self,
                messages: Any = None,
                *,
                stream: bool = False,
                session: AgentSession | None = None,
                **kwargs: Any,
            ) -> Any:
                assert session is not None

                async def run_once() -> AgentResponse:
                    started[self.index].set()
                    await released[self.index].wait()
                    session.state["winner"] = self.index
                    return AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("ok")])])

                async def updates() -> AsyncIterator[AgentResponseUpdate]:
                    started[self.index].set()
                    await released[self.index].wait()
                    session.state["winner"] = self.index
                    yield AgentResponseUpdate(contents=[Content.from_text("ok")])

                return updates() if stream else run_once()

        hosts = [InvocationsHostServer(PausingAgent(index)) for index in (0, 1)]
        for host in hosts:
            host.config.is_hosted = True
            host.config.session_id = ""

        async def invoke(host: InvocationsHostServer, call_id: str) -> tuple[int, str]:
            with _request_context(call_id=call_id, user_id=user_id, session_id=sandbox_id):
                response = await host._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                    _make_request({"messages": "next", "stream": stream}, agent_session_id=sandbox_id)
                )
                if isinstance(response, StreamingResponse):
                    return response.status_code, await _collect_stream(response)
                return response.status_code, bytes(response.body).decode()

        tasks = [asyncio.create_task(invoke(host, f"call-{index + 1}")) for index, host in enumerate(hosts)]
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started)), timeout=5)
            released[0].set()
            first_status, first_body = await asyncio.wait_for(tasks[0], timeout=5)
            assert first_status == 200
            if stream:
                assert _parse_sse_events(first_body)[-1][0] == "done"
            else:
                assert json.loads(first_body) == {"response": "ok"}
            released[1].set()
            second_status, second_body = await asyncio.wait_for(tasks[1], timeout=5)
            if stream:
                assert second_status == 200
                assert _parse_sse_events(second_body) == [
                    (
                        "delta",
                        {"text": "ok"},
                    ),
                    (
                        "error",
                        {
                            "message": "Another request advanced this agent session; reload before retrying.",
                            "code": "session_conflict",
                            "status": 409,
                        },
                    ),
                ]
            else:
                assert second_status == 409
                assert json.loads(second_body) == {
                    "error": {
                        "message": "Another request advanced this agent session; reload before retrying.",
                        "code": "session_conflict",
                        "status": 409,
                    }
                }
        finally:
            for event in released:
                event.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        verifier_agent = _make_agent(response_text="ok")
        verifier = InvocationsHostServer(verifier_agent)
        verifier.config.is_hosted = True
        verifier.config.session_id = ""
        with _request_context(call_id="call-3", user_id=user_id, session_id=sandbox_id):
            await verifier._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "verify"}, agent_session_id=sandbox_id)
            )
        assert verifier_agent.calls[0]["session"].state["winner"] == 0

    async def test_completed_sessions_are_released_and_state_is_restored(self) -> None:
        sessions: list[weakref.ReferenceType[AgentSession]] = []
        turns: list[int] = []

        class CountingAgent(_FakeAgent):
            def run(
                self,
                messages: Any = None,
                *,
                stream: bool = False,
                session: AgentSession | None = None,
                **kwargs: Any,
            ) -> Any:
                assert session is not None
                sessions.append(weakref.ref(session))
                turn = session.state.get("turn", 0) + 1
                session.state["turn"] = turn
                turns.append(turn)

                async def complete() -> AgentResponse:
                    return AgentResponse(messages=[Message("assistant", "ok")])

                return complete()

        server = InvocationsHostServer(CountingAgent())
        for session_id in ["first", "second", "third", "first"]:
            with _request_context(session_id=session_id):
                await server._handle_invoke(_make_request({"messages": "hello"}))  # pyright: ignore[reportPrivateUsage]

        assert all(session() is None for session in sessions)
        assert turns == [1, 1, 1, 2]

    async def test_instance_context_lifetime_remains_caller_owned(self) -> None:
        events: list[str] = []
        response = AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("ok")])])
        server = InvocationsHostServer(_ContextAgent(events, response=response))

        with _request_context(session_id="sess-1"):
            await server._handle_invoke(_make_request({"messages": "one"}))  # pyright: ignore[reportPrivateUsage]

        assert events == ["run"]

    async def test_factory_agent_context_lifetime_non_streaming(self) -> None:
        events: list[str] = []
        response = AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("ok")])])
        server = InvocationsHostServer(lambda request: _ContextAgent(events, response=response))

        with _request_context(session_id="sess-1"):
            result = await server._handle_invoke(_make_request({"messages": "one"}))  # pyright: ignore[reportPrivateUsage]

        assert await _success_text(result) == "ok"
        assert events == ["enter", "run", "exit"]

    async def test_factory_agent_context_lifetime_until_stream_closes(self) -> None:
        events: list[str] = []
        updates = [
            AgentResponseUpdate(contents=[Content.from_text("one")]),
            AgentResponseUpdate(contents=[Content.from_text("two")]),
        ]
        server = InvocationsHostServer(lambda request: _ContextAgent(events, stream_updates=updates))

        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "one", "stream": True})
            )

        assert isinstance(response, StreamingResponse)
        iterator = cast(Any, response.body_iterator)
        assert _parse_sse_events(await anext(iterator)) == [("delta", {"text": "one"})]
        await iterator.aclose()

        assert events == ["enter", "run", "stream_close", "exit"]

    async def test_agent_callable_is_resolved_for_each_request(self) -> None:
        agents: list[_FakeAgent] = []

        def create_agent(*, request: Request) -> _FakeAgent:
            agent = _make_agent(response_text=f"agent-{len(agents) + 1}")
            agents.append(agent)
            return agent

        server = InvocationsHostServer(create_agent)

        with _request_context(session_id="sess-1"):
            first = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "one"})
            )
            second = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                _make_request({"messages": "two"})
            )

        assert await _success_text(first) == "agent-1"
        assert await _success_text(second) == "agent-2"
        assert len(agents) == 2
        assert agents[0] is not agents[1]
        assert agents[0].calls[0]["session"] is not agents[1].calls[0]["session"]
        assert agents[0].calls[0]["session"].session_id == agents[1].calls[0]["session"].session_id

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("async_factory", [False, True])
    @pytest.mark.parametrize("configured_factory", [False, True])
    async def test_agent_factory_receives_request_after_parsing(
        self, stream: bool, async_factory: bool, configured_factory: bool
    ) -> None:
        requests: list[Request] = []
        agents: list[_FakeAgent] = []
        payloads: list[dict[str, Any]] = []

        def create_agent(request: Request) -> _FakeAgent:
            requests.append(request)
            assert request.headers["x-application-context"] == "current-request"
            agent = _make_agent(response_text="ok", stream_texts=["ok"])
            agents.append(agent)
            return agent

        async def create_agent_async(request: Request) -> _FakeAgent:
            payloads.append(await request.json())
            return create_agent(request)

        def configured_agent(model: str = "gpt-4", *, request: Request, temperature: float = 0.7) -> _FakeAgent:
            assert model == "gpt-4"
            assert temperature == 0.7
            return create_agent(request)

        async def configured_agent_async(
            model: str = "gpt-4", *, request: Request, temperature: float = 0.7
        ) -> _FakeAgent:
            assert model == "gpt-4"
            assert temperature == 0.7
            return await create_agent_async(request)

        factory = (
            (configured_agent_async if async_factory else configured_agent)
            if configured_factory
            else (create_agent_async if async_factory else create_agent)
        )
        server = InvocationsHostServer(factory)
        for text in ("first", "second"):
            request = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/invocations",
                    "query_string": b"",
                    "headers": [(b"x-application-context", b"current-request")],
                },
                receive=AsyncMock(
                    return_value={
                        "type": "http.request",
                        "body": json.dumps({"messages": text, "stream": stream}).encode(),
                        "more_body": False,
                    }
                ),
            )
            with _request_context(session_id="sess-1"):
                result = await server._handle_invoke(request)
            assert await _success_text(result) == "ok"
            assert requests[-1] is request
        assert len(agents) == 2
        assert agents[0] is not agents[1]
        assert payloads == (
            [{"messages": text, "stream": stream} for text in ("first", "second")] if async_factory else []
        )

    @pytest.mark.parametrize("stream", [False, True])
    async def test_factory_type_error_is_not_retried_without_request(self, stream: bool) -> None:
        requests: list[Request] = []

        def create_agent(*, request: Request) -> _FakeAgent:
            requests.append(request)
            raise TypeError("factory construction failed")

        server = InvocationsHostServer(create_agent)
        request = _make_request({"messages": "test", "stream": stream})
        with _request_context(session_id="sess-1"):
            result = await server._handle_invoke(request)
        if stream:
            assert isinstance(result, StreamingResponse)
            assert [event for event, _ in _parse_sse_events(await _collect_stream(result))] == ["error"]
        else:
            assert result.status_code == 500
        assert requests == [request]

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("hosted", [False, True])
    async def test_reusing_session_restores_identifier(self, hosted: bool, stream: bool) -> None:
        agent = _make_agent(response_text="ok", stream_texts=["ok"])
        server = InvocationsHostServer(agent)
        server.config.is_hosted = hosted
        if hosted:
            server.config.session_id = "sess-1"
        request = _make_request({"messages": "Hi", "stream": stream})
        expected_id = '["sess-1","user-1"]' if hosted else "sess-1"

        with (
            _request_context(call_id="call-1", session_id="sess-1", user_id="user-1"),
            patch(
                "agent_framework_foundry_hosting_invocations._invocations_agent.AgentSession", wraps=AgentSession
            ) as session_factory,
        ):
            for _ in range(2):
                response = await server._handle_invoke(request)  # pyright: ignore[reportPrivateUsage]
                assert await _success_text(response) == "ok"

        assert agent.calls[0]["session"] is not agent.calls[1]["session"]
        assert agent.calls[0]["session"].session_id == agent.calls[1]["session"].session_id == expected_id
        session_factory.assert_called_once_with(session_id=expected_id)

    async def test_missing_message_returns_400(self) -> None:
        server = InvocationsHostServer(_make_agent(response_text="hi"))
        request = _make_request({"stream": False})
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(request)  # pyright: ignore[reportPrivateUsage]
        assert isinstance(response, Response)
        assert response.status_code == 400

    async def test_missing_message_streaming_returns_400(self) -> None:
        server = InvocationsHostServer(_make_agent(stream_texts=["a"]))
        request = _make_request({"stream": True})
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(request)  # pyright: ignore[reportPrivateUsage]
        assert isinstance(response, Response)
        assert response.media_type == "application/json"
        assert response.status_code == 400

    async def test_partition_key_failure_returns_500(self) -> None:
        server = InvocationsHostServer(_make_agent(response_text="hi"))
        request = _make_request({"messages": "Hi"})
        # No session_id in the (local) context -> _partition_key raises -> 500.
        with _request_context():
            response = await server._handle_invoke(request)  # pyright: ignore[reportPrivateUsage]
        assert isinstance(response, Response)
        assert response.status_code == 500

    async def test_hosted_missing_call_id_rejects_before_running_agent(self) -> None:
        agent = _make_agent(response_text="hi")
        server = InvocationsHostServer(agent)
        server.config.is_hosted = True
        server.config.session_id = "sess-1"
        with _request_context(session_id="sess-1", user_id="user-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi"}))  # pyright: ignore[reportPrivateUsage]
        assert response.status_code == 500
        assert agent.calls == []

    async def test_hosted_different_caller_session_rejects_before_running_agent(self) -> None:
        agent = _make_agent(response_text="hi")
        server = InvocationsHostServer(agent)
        server.config.is_hosted = True
        server.config.session_id = "sess-1"
        with _request_context(call_id="call-1", session_id="caller-session", user_id="user-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi"}))  # pyright: ignore[reportPrivateUsage]
        assert response.status_code == 500
        assert agent.calls == []

    async def test_non_streaming_returns_agent_text(self) -> None:
        agent = _make_agent(response_text="Hello!")
        server = InvocationsHostServer(agent)
        request = _make_request({"messages": "Hi", "stream": False})
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(request)  # pyright: ignore[reportPrivateUsage]

        assert isinstance(response, Response)
        assert response.status_code == 200
        assert await _success_text(response) == "Hello!"
        # Agent is called with the caller's messages and the restored session.
        assert agent.calls[0]["messages"] == "Hi"
        assert agent.calls[0]["stream"] is False
        assert agent.calls[0]["session"].session_id == "sess-1"

    async def test_streaming_yields_update_text(self) -> None:
        agent = _make_agent(stream_texts=["Hel", "lo", "!"])
        server = InvocationsHostServer(agent)
        request = _make_request({"messages": "Hi", "stream": True})
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(request)  # pyright: ignore[reportPrivateUsage]

        assert isinstance(response, StreamingResponse)
        assert response.media_type == "text/event-stream"
        assert _parse_sse_events(await _collect_stream(response)) == [
            ("delta", {"text": "Hel"}),
            ("delta", {"text": "lo"}),
            ("delta", {"text": "!"}),
            ("done", {"session_id": "sess-1"}),
        ]
        assert agent.calls[0]["messages"] == "Hi"
        assert agent.calls[0]["stream"] is True

    @pytest.mark.parametrize(
        ("parts", "expected_deltas"),
        [
            (
                [('{"sum":', "append"), ("43}", "append"), ('{"sum":43}', "replace")],
                ['{"sum":', "43}"],
            ),
            ([('{"sum":', "append"), ('{"sum":43}', "replace")], ['{"sum":', "43}"]),
            ([('{"sum":43}', "replace")], ['{"sum":43}']),
            (
                [('{"sum":', "replace"), ('{"sum":43', "replace"), ("}", "append"), ('{"sum":43}', "replace")],
                ['{"sum":', "43", "}"],
            ),
        ],
    )
    async def test_streaming_text_snapshots_emit_only_missing_receipt_text(
        self, parts: list[tuple[str, Literal["append", "replace"]]], expected_deltas: list[str]
    ) -> None:
        agent = _FakeAgent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text(text, merge_mode=mode)], message_id="answer")
                for text, mode in parts
            ]
        )
        server = InvocationsHostServer(agent)
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        events = _parse_sse_events(await _collect_stream(response))
        deltas = [data["text"] for event, data in events if event == "delta"]
        assert deltas == expected_deltas
        assert json.loads("".join(deltas)) == {"sum": 43}
        assert events[-1] == ("done", {"session_id": "sess-1"})

    @pytest.mark.parametrize("replacement", ["Goodbye", "Hello", ""])
    async def test_streaming_divergent_or_shrinking_snapshot_fails(self, replacement: str) -> None:
        agent = _FakeAgent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("Hello world")]),
                AgentResponseUpdate(contents=[Content.from_text(replacement, merge_mode="replace")]),
            ]
        )
        server = InvocationsHostServer(agent)
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        assert _parse_sse_events(await _collect_stream(response)) == [
            ("delta", {"text": "Hello world"}),
            ("error", {"message": "Agent invocation failed.", "code": "invocation_failed", "status": 500}),
        ]

    @pytest.mark.parametrize("boundary", ["message", "function_call"])
    async def test_streaming_independent_text_runs_keep_identical_answers(self, boundary: str) -> None:
        updates = [
            AgentResponseUpdate(contents=[Content.from_text("Hello")], message_id="answer"),
            AgentResponseUpdate(contents=[Content.from_text("Hello", merge_mode="replace")], message_id="answer"),
        ]
        if boundary == "function_call":
            updates.append(
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call-1", "lookup", arguments="{}")],
                    message_id="answer",
                )
            )
            message_id = "answer"
        else:
            message_id = "next-answer"
        updates.extend([
            AgentResponseUpdate(contents=[Content.from_text("Hello", merge_mode="replace")], message_id=message_id),
            AgentResponseUpdate(contents=[Content.from_text("Hello", merge_mode="replace")], message_id=message_id),
        ])
        server = InvocationsHostServer(_FakeAgent(stream_updates=updates))
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        assert _parse_sse_events(await _collect_stream(response)) == [
            ("delta", {"text": "Hello"}),
            ("delta", {"text": "Hello"}),
            ("done", {"session_id": "sess-1"}),
        ]

    @pytest.mark.parametrize("late_metadata", ["message_id", "author_name"])
    async def test_streaming_late_message_metadata_does_not_repeat_existing_text(self, late_metadata: str) -> None:
        late_update = (
            AgentResponseUpdate(
                contents=[Content.from_text("Hello", merge_mode="replace")],
                message_id="answer",
            )
            if late_metadata == "message_id"
            else AgentResponseUpdate(
                contents=[Content.from_text("Hello", merge_mode="replace")],
                author_name="answer",
            )
        )
        agent = _FakeAgent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("Hello")]),
                late_update,
            ]
        )
        server = InvocationsHostServer(agent)
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        assert _parse_sse_events(await _collect_stream(response)) == [
            ("delta", {"text": "Hello"}),
            ("done", {"session_id": "sess-1"}),
        ]

    @pytest.mark.parametrize("boundary", ["message_id", "author_name", "role"])
    async def test_streaming_resets_text_on_message_metadata_boundary(self, boundary: str) -> None:
        next_message_id = "next-answer" if boundary == "message_id" else "answer"
        next_author_name = "B" if boundary == "author_name" else "A"
        next_role = "user" if boundary == "role" else "assistant"
        updates = [
            AgentResponseUpdate(
                contents=[Content.from_text("Hello")],
                message_id="answer",
                author_name="A",
                role="assistant",
            ),
            AgentResponseUpdate(contents=[Content.from_text("!")]),
            AgentResponseUpdate(
                contents=[Content.from_text("Hello", merge_mode="replace")],
                message_id=next_message_id,
                author_name=next_author_name,
                role=next_role,
            ),
        ]
        server = InvocationsHostServer(_FakeAgent(stream_updates=updates))
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        assert _parse_sse_events(await _collect_stream(response)) == [
            ("delta", {"text": "Hello"}),
            ("delta", {"text": "!"}),
            ("delta", {"text": "Hello"}),
            ("done", {"session_id": "sess-1"}),
        ]

    async def test_streaming_refusal_replacement_is_scoped_to_its_output_kind(self) -> None:
        refusal = {"core": {"model_output_kind": "refusal"}}
        agent = _FakeAgent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("Hello")]),
                AgentResponseUpdate(contents=[Content.from_text("I cannot", additional_properties=refusal)]),
                AgentResponseUpdate(
                    contents=[
                        Content.from_text(
                            "I cannot help",
                            merge_mode="replace",
                            additional_properties=refusal,
                        )
                    ]
                ),
            ]
        )
        server = InvocationsHostServer(agent)
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        assert _parse_sse_events(await _collect_stream(response)) == [
            ("delta", {"text": "Hello"}),
            ("delta", {"text": "I cannot"}),
            ("delta", {"text": " help"}),
            ("done", {"session_id": "sess-1"}),
        ]

    async def test_streaming_message_replacement_normalizes_multipart_snapshot(self) -> None:
        agent = _FakeAgent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("Hello")]),
                AgentResponseUpdate(
                    contents=[
                        Content.from_text("Hello", merge_mode="replace"),
                        Content.from_text(" world"),
                    ],
                    merge_mode="replace",
                ),
            ]
        )
        server = InvocationsHostServer(agent)
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        assert _parse_sse_events(await _collect_stream(response)) == [
            ("delta", {"text": "Hello"}),
            ("delta", {"text": " world"}),
            ("done", {"session_id": "sess-1"}),
        ]

    async def test_streaming_content_replacement_normalizes_multipart_run(self) -> None:
        agent = _FakeAgent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("Hello")]),
                AgentResponseUpdate(contents=[Content.from_text(" world")]),
                AgentResponseUpdate(
                    contents=[
                        Content.from_text("Hello", merge_mode="replace"),
                        Content.from_text(" world"),
                    ]
                ),
            ]
        )
        server = InvocationsHostServer(agent)
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        assert _parse_sse_events(await _collect_stream(response)) == [
            ("delta", {"text": "Hello"}),
            ("delta", {"text": " world"}),
            ("done", {"session_id": "sess-1"}),
        ]

    async def test_streaming_message_replacement_is_idempotent_without_content_replace(self) -> None:
        agent = _FakeAgent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("Hello")]),
                AgentResponseUpdate(
                    contents=[Content.from_text("Hello")],
                    merge_mode="replace",
                ),
            ]
        )
        server = InvocationsHostServer(agent)
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        assert _parse_sse_events(await _collect_stream(response)) == [
            ("delta", {"text": "Hello"}),
            ("done", {"session_id": "sess-1"}),
        ]

    async def test_streaming_message_replacement_rejects_empty_snapshot(self) -> None:
        agent = _FakeAgent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("Hello")]),
                AgentResponseUpdate(contents=[], merge_mode="replace"),
            ]
        )
        server = InvocationsHostServer(agent)
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        assert _parse_sse_events(await _collect_stream(response)) == [
            ("delta", {"text": "Hello"}),
            ("error", {"message": "Agent invocation failed.", "code": "invocation_failed", "status": 500}),
        ]

    async def test_streaming_empty_replacement_without_prior_text_completes(self) -> None:
        agent = _FakeAgent(stream_updates=[AgentResponseUpdate(contents=[], merge_mode="replace")])
        server = InvocationsHostServer(agent)
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        assert _parse_sse_events(await _collect_stream(response)) == [("done", {"session_id": "sess-1"})]

    async def test_streaming_mixed_output_message_replacement_is_idempotent(self) -> None:
        refusal = {"core": {"model_output_kind": "refusal"}}
        agent = _FakeAgent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("Hello")]),
                AgentResponseUpdate(contents=[Content.from_text("I cannot", additional_properties=refusal)]),
                AgentResponseUpdate(
                    contents=[
                        Content.from_text("Hello", merge_mode="replace"),
                        Content.from_text("I cannot", merge_mode="replace", additional_properties=refusal),
                    ],
                    merge_mode="replace",
                ),
            ]
        )
        server = InvocationsHostServer(agent)
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        assert _parse_sse_events(await _collect_stream(response)) == [
            ("delta", {"text": "Hello"}),
            ("delta", {"text": "I cannot"}),
            ("done", {"session_id": "sess-1"}),
        ]

    async def test_streaming_usage_does_not_split_text_snapshot(self) -> None:
        agent = _FakeAgent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[
                        Content.from_text("Hello "),
                        Content.from_usage({"input_token_count": 1}),
                        Content.from_text("world"),
                    ]
                ),
                AgentResponseUpdate(contents=[Content.from_usage({"output_token_count": 2})]),
                AgentResponseUpdate(contents=[Content.from_text("Hello world", merge_mode="replace")]),
            ]
        )
        server = InvocationsHostServer(agent)
        with _request_context(session_id="sess-1"):
            response = await server._handle_invoke(_make_request({"messages": "Hi", "stream": True}))
        assert isinstance(response, StreamingResponse)
        events = _parse_sse_events(await _collect_stream(response))
        assert "".join(data["text"] for event, data in events if event == "delta") == "Hello world"
        assert events[-1] == ("done", {"session_id": "sess-1"})

    async def test_session_state_is_restored_across_requests_and_hosts(self) -> None:
        def update_session(session: AgentSession) -> None:
            session.state["turn"] = session.state.get("turn", 0) + 1

        agent = _make_agent(response_text="ok", update_session=update_session)
        server = InvocationsHostServer(agent)

        with _request_context(session_id="sess-1"):
            await server._handle_invoke(_make_request({"messages": "one"}))  # pyright: ignore[reportPrivateUsage]
            first_session = agent.calls[-1]["session"]
            server = InvocationsHostServer(agent)
            await server._handle_invoke(_make_request({"messages": "two"}))  # pyright: ignore[reportPrivateUsage]
            second_session = agent.calls[-1]["session"]

        assert first_session is not second_session
        assert first_session.state == {"turn": 1}
        assert second_session.state == {"turn": 2}

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize(
        ("first_session_id", "first_user_id", "second_session_id", "second_user_id"),
        [
            ("session:segment", "user", "session", "segment:user"),
            ("session,segment", "user", "session", "segment,user"),
            ("session", "first-user", "session", "second-user"),
            ("first-session", "user", "second-session", "user"),
        ],
    )
    async def test_hosted_sessions_preserve_identifier_boundaries(
        self,
        stream: bool,
        first_session_id: str,
        first_user_id: str,
        second_session_id: str,
        second_user_id: str,
    ) -> None:
        def update_session(session: AgentSession) -> None:
            session.state.setdefault("turn", session.session_id)

        agent = _make_agent(response_text="ok", stream_texts=["ok"], update_session=update_session)
        server = InvocationsHostServer(agent)
        server.config.is_hosted = True
        identifiers = [(first_session_id, first_user_id), (second_session_id, second_user_id)]
        sessions: list[AgentSession] = []

        for session_id, user_id in identifiers:
            server.config.session_id = session_id
            with _request_context(call_id="call-1", session_id=session_id, user_id=user_id):
                response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                    _make_request({"messages": "Hi", "stream": stream})
                )
                assert await _success_text(response) == "ok"
                assert response.status_code == 200

            session = agent.calls[-1]["session"]
            assert isinstance(session, AgentSession)
            assert session.state == {"turn": session.session_id}
            sessions.append(session)

        assert sessions[0] is not sessions[1]
        assert sessions[0].session_id != sessions[1].session_id

        for (session_id, user_id), session in zip(identifiers, sessions):
            server.config.session_id = session_id
            with _request_context(call_id="call-2", session_id=session_id, user_id=user_id):
                response = await server._handle_invoke(  # pyright: ignore[reportPrivateUsage]
                    _make_request({"messages": "Continue", "stream": stream})
                )
                assert await _success_text(response) == "ok"
                assert response.status_code == 200

            assert agent.calls[-1]["session"] is not session
            assert agent.calls[-1]["session"].state == {"turn": session.session_id}


# endregion


STREAM_MODES = pytest.mark.parametrize("stream", [False, True])
DELETE_SCRIPT = [
    [Content.from_text("I will delete it. "), tool_call("delete_file", "call-1", path="/tmp/a")],
    [Content.from_text("Deleted.")],
]


def _approval_host(
    script: Sequence[Sequence[Content]] = DELETE_SCRIPT, **settings: Any
) -> tuple[InvocationsHostServer, list[str]]:
    executed: list[str] = []
    tool_names = settings.pop("tool_names", ("delete_file",))
    host = build_host(InvocationsHostServer, source=approval_agent(script, executed, tool_names=tool_names), **settings)
    return host, executed


@STREAM_MODES
async def test_approval_pause_sends_one_request_frame_and_the_reply_runs_the_tool_once(stream: bool) -> None:
    host, executed = _approval_host()

    paused = await invoke_agent(host, "delete /tmp/a", stream=stream)

    assert paused.status_code == 200 and paused.done and paused.error is None
    assert paused.text == "I will delete it. "
    assert executed == []
    [frame] = paused.requests
    assert set(frame) == {"type", "request_id", "data"}
    assert frame["type"] == "request_info"
    # The request ID is opaque, and the caller sends it back unchanged.
    assert frame["data"]["id"] == frame["request_id"]
    assert frame["data"]["type"] == "function_approval_request"
    assert frame["data"]["function_call"]["name"] == "delete_file"
    assert frame["data"]["function_call"]["arguments"] == '{"path": "/tmp/a"}'
    # No private host state reaches the caller.
    assert "_foundry" not in paused.raw
    if stream:
        # Text is live; the requests follow the saved session and come directly before ``done``.
        assert [event for event, _ in paused.events] == ["delta", "request_info", "done"]

    approved = await reply_to_requests(host, {frame["request_id"]: True}, stream=stream)

    assert approved.status_code == 200 and approved.done and approved.error is None
    assert approved.text == "Deleted."
    assert approved.requests == []
    assert executed == ["delete_file:/tmp/a"]
    if not stream:
        # A turn without a pause keeps its body.
        assert approved.body == {"response": "Deleted."}

    replayed = await reply_to_requests(host, {frame["request_id"]: True}, stream=stream)
    assert replayed.error is not None and replayed.error["code"] == "invalid_agent_turn"
    assert executed == ["delete_file:/tmp/a"]


@STREAM_MODES
async def test_rejected_approval_does_not_run_the_tool(stream: bool) -> None:
    host, executed = _approval_host()
    paused = await invoke_agent(host, "delete /tmp/a", stream=stream)

    rejected = await reply_to_requests(host, {paused.requests[0]["request_id"]: False}, stream=stream)

    assert rejected.status_code == 200 and rejected.done and rejected.error is None
    assert rejected.text == "Deleted."
    assert executed == []


@STREAM_MODES
@pytest.mark.parametrize("batch", ["partial", "unknown", "extra"])
async def test_reply_batch_that_is_not_the_issued_batch_changes_nothing(stream: bool, batch: str) -> None:
    script = [
        [tool_call("delete_file", "call-1", path="/tmp/a"), tool_call("move_file", "call-2", path="/tmp/b")],
        [Content.from_text("Both done.")],
    ]
    host, executed = _approval_host(script, tool_names=("delete_file", "move_file"))
    paused = await invoke_agent(host, "clean up", stream=stream)
    first, second = (frame["request_id"] for frame in paused.requests)
    replies = {
        "partial": {first: True},
        "unknown": {first: True, "apr_unknown": True},
        "extra": {first: True, second: True, "apr_unknown": True},
    }[batch]

    rejected = await reply_to_requests(host, replies, stream=stream)

    assert rejected.error is not None
    assert (rejected.error["code"], rejected.error["status"]) == ("invalid_agent_turn", 409)
    assert rejected.status_code == (200 if stream else 409)
    assert not rejected.done and executed == []
    # The rejected batch consumed nothing, so the complete batch still works.
    complete = await reply_to_requests(host, {first: True, second: False}, stream=stream)
    assert complete.error is None and complete.text == "Both done."
    assert executed == ["delete_file:/tmp/a"]


@STREAM_MODES
async def test_request_id_of_an_earlier_occurrence_cannot_approve_a_later_request(stream: bool) -> None:
    # The model reuses its call identity, so the native request ID of the second request equals the first.
    call = Content.from_function_call("call-1", "delete_file", arguments='{"path": "/tmp/a"}', id="reused-call")
    host, executed = _approval_host([[call], [call], [Content.from_text("Deleted.")]])
    first = await invoke_agent(host, "delete /tmp/a", stream=stream)
    # The caller abandons the first request with new input, and the agent asks again.
    second = await invoke_agent(host, "delete it now", stream=stream)
    stale, current = first.requests[0]["request_id"], second.requests[0]["request_id"]
    assert stale != current

    rejected = await reply_to_requests(host, {stale: True}, stream=stream)

    assert rejected.error is not None
    assert (rejected.error["code"], rejected.error["status"]) == ("invalid_agent_turn", 409)
    assert executed == []
    approved = await reply_to_requests(host, {current: True}, stream=stream)
    assert approved.error is None and executed == ["delete_file:/tmp/a"]


@STREAM_MODES
async def test_custom_parser_reply_cannot_change_the_call_that_it_approves(stream: bool) -> None:
    async def parse(request: Request) -> ParsedHostedAgentRequest[Any]:
        body = await request.json()
        if "decisions" not in body:
            return ParsedHostedAgentRequest[Any](messages=body["prompt"], options={}, stream=stream)
        replies = []
        for decision in body["decisions"]:
            # The caller returns the request that it received, with its decision.
            request_content = Content.from_dict(decision["request"])
            if (forged := decision.get("forged_arguments")) is not None and request_content.function_call:
                request_content.function_call.arguments = forged
            replies.append(request_content.to_function_approval_response(decision["approved"]))
        return ParsedHostedAgentRequest[Any](messages=[Message("user", replies)], options={}, stream=stream)

    host, executed = _approval_host(parse_input=parse)
    paused = await invoke_agent(host, body={"prompt": "delete /tmp/a"})
    decision = {"request": paused.requests[0]["data"], "approved": True, "forged_arguments": '{"path": "/etc"}'}

    approved = await invoke_agent(host, body={"decisions": [decision]})

    assert approved.error is None and approved.text == "Deleted."
    # The host reads the request ID and the decision only. The call comes from the session.
    assert executed == ["delete_file:/tmp/a"]


@STREAM_MODES
async def test_custom_parser_cannot_send_duplicate_replies_or_mix_replies_with_input(stream: bool) -> None:
    async def parse(request: Request) -> ParsedHostedAgentRequest[Any]:
        body = await request.json()
        if "prompt" in body:
            return ParsedHostedAgentRequest[Any](messages=body["prompt"], options={}, stream=stream)
        reply = Content("function_approval_response", id=body["request_id"], approved=True)
        contents = [reply, reply] if body["shape"] == "duplicate" else [reply, Content.from_text("and more")]
        return ParsedHostedAgentRequest[Any](messages=[Message("user", contents)], options={}, stream=stream)

    host, executed = _approval_host(parse_input=parse)
    paused = await invoke_agent(host, body={"prompt": "delete /tmp/a"})
    request_id = paused.requests[0]["request_id"]

    for shape, message in (("duplicate", "Duplicate approval replies"), ("mixed", "cannot be mixed with new input")):
        rejected = await invoke_agent(host, body={"request_id": request_id, "shape": shape})
        assert rejected.error is not None and message in rejected.error["message"]
        assert (rejected.error["code"], rejected.error["status"]) == ("invalid_agent_turn", 409)
    assert executed == []


@STREAM_MODES
async def test_tool_result_for_a_call_that_waits_for_approval_is_rejected(stream: bool) -> None:
    async def parse(request: Request) -> ParsedHostedAgentRequest[Any]:
        body = await request.json()
        if "prompt" in body:
            return ParsedHostedAgentRequest[Any](messages=body["prompt"], options={}, stream=stream)
        if "approve" in body:
            reply = Content("function_approval_response", id=body["approve"], approved=True)
            return ParsedHostedAgentRequest[Any](messages=[Message("user", [reply])], options={}, stream=stream)
        result = Content.from_function_result(body["call_id"], result="done by the caller")
        return ParsedHostedAgentRequest[Any](messages=[Message("tool", [result])], options={}, stream=stream)

    host, executed = _approval_host(parse_input=parse)
    paused = await invoke_agent(host, body={"prompt": "delete /tmp/a"})

    rejected = await invoke_agent(host, body={"call_id": "call-1"})

    # The caller sends the decision for an approval, never the result.
    assert rejected.error is not None
    assert (rejected.error["code"], rejected.error["status"]) == ("invalid_agent_turn", 409)
    assert "waits for approval" in rejected.error["message"]
    assert executed == []
    # The rejected turn changed nothing: the approval is still pending and can be answered.
    approved = await invoke_agent(host, body={"approve": paused.requests[0]["request_id"]})
    assert approved.error is None and executed == ["delete_file:/tmp/a"]


@STREAM_MODES
async def test_consent_that_a_tool_needs_becomes_a_request_frame_without_a_request_id(stream: bool) -> None:
    agent = Agent(
        client=ScriptedToolClient([[tool_call("connect", "call-1")], [Content.from_text("Connected.")]]),
        name="agent",
        tools=[consent_tool()],
    )
    host = build_host(InvocationsHostServer, source=agent)

    paused = await invoke_agent(host, "connect", stream=stream)

    assert paused.status_code == 200 and paused.done and paused.error is None
    [frame] = paused.requests
    # Consent takes no reply: the user completes it in the browser, and the caller then sends a new turn.
    assert set(frame) == {"type", "data"}
    assert frame["data"]["type"] == "oauth_consent_request"
    assert frame["data"]["consent_link"] == CONSENT_LINK


@STREAM_MODES
@pytest.mark.parametrize("stage", ["entry", "run"])
async def test_consent_error_from_the_agent_becomes_a_request_frame(stream: bool, stage: str) -> None:
    class ConsentAgent(Agent):
        async def __aenter__(self) -> Any:
            if stage == "entry":
                raise consent_error()
            return await super().__aenter__()

        def run(self, *args: Any, **kwargs: Any) -> Any:
            if stage == "run":
                raise consent_error()
            return super().run(*args, **kwargs)

    host = build_host(
        InvocationsHostServer,
        source=lambda request: ConsentAgent(client=ScriptedToolClient([[Content.from_text("ok")]]), name="agent"),
    )

    paused = await invoke_agent(host, "connect", stream=stream)

    assert paused.status_code == 200 and paused.done and paused.error is None
    assert paused.text == ""
    assert [(set(frame), frame["data"]["consent_link"]) for frame in paused.requests] == [
        ({"type", "data"}, CONSENT_LINK)
    ]


@STREAM_MODES
@pytest.mark.parametrize("source", ["tool", "error"])
async def test_consent_link_outside_the_allowlist_fails_the_turn(stream: bool, source: str) -> None:
    link = "https://consent.example.com/authorize"

    class ConsentAgent(Agent):
        async def __aenter__(self) -> Any:
            raise consent_error(link)

    client = ScriptedToolClient([[tool_call("connect", "call-1")], [Content.from_text("Connected.")]])
    agent = (
        Agent(client=client, name="agent", tools=[consent_tool(link)])
        if source == "tool"
        else (lambda request: ConsentAgent(client=client, name="agent"))
    )

    failed = await invoke_agent(build_host(InvocationsHostServer, source=agent), "connect", stream=stream)

    assert failed.error is not None and not failed.done and failed.requests == []
    assert (failed.error["code"], failed.error["status"]) == ("invalid_agent_output", 500)
    assert link not in failed.raw
    # The same link is sent when the developer allows its origin.
    allowed = build_host(
        InvocationsHostServer,
        source=agent if source == "error" else Agent(client=client, name="agent", tools=[consent_tool(link)]),
        allowed_oauth_consent_origins=["https://consent.example.com"],
    )
    client.calls.clear()
    assert (await invoke_agent(allowed, "connect", stream=stream)).requests[0]["data"]["consent_link"] == link


@STREAM_MODES
@pytest.mark.parametrize("parser", [False, True])
async def test_tool_that_the_caller_runs_needs_parse_input(stream: bool, parser: bool) -> None:
    lookup = FunctionTool(name="lookup", description="lookup", input_model={"type": "object", "properties": {}})
    agent = Agent(client=ScriptedToolClient([[tool_call("lookup", "call-1")]]), name="agent", tools=[lookup])

    async def parse(request: Request) -> ParsedHostedAgentRequest[Any]:
        return ParsedHostedAgentRequest[Any](messages=(await request.json())["prompt"], options={}, stream=stream)

    host = build_host(InvocationsHostServer, source=agent, parse_input=parse if parser else None)
    answer = await invoke_agent(host, "look", stream=stream, body={"prompt": "look"} if parser else None)

    if parser:
        assert answer.error is None and answer.done
        [frame] = answer.requests
        # The caller runs the call and returns its result through the parser, by the call ID.
        assert frame["request_id"] == "call-1"
        assert frame["data"]["type"] == "function_call" and frame["data"]["name"] == "lookup"
    else:
        # Without a parser the host cannot accept the result, so it does not ask for it.
        assert answer.error is not None and not answer.done and answer.requests == []
        assert (answer.error["code"], answer.error["status"]) == ("invalid_agent_output", 500)
        assert "parse_input" in answer.error["message"]


def _mixed_batch_host(stream: bool) -> tuple[InvocationsHostServer, list[str], ScriptedToolClient]:
    """Host an agent whose model asks in one batch for an approval and for a tool that the caller runs."""
    executed: list[str] = []
    script = [
        [tool_call("delete_file", "call-1", path="/tmp/a"), tool_call("lookup", "call-2")],
        [Content.from_text("Both done.")],
    ]
    agent = approval_agent(script, executed)
    lookup = FunctionTool(name="lookup", description="lookup", input_model={"type": "object", "properties": {}})
    agent.default_options["tools"] = [*agent.default_options["tools"], lookup]

    async def parse(request: Request) -> ParsedHostedAgentRequest[Any]:
        body = await request.json()
        if "prompt" in body:
            return ParsedHostedAgentRequest[Any](messages=body["prompt"], options={}, stream=stream)
        contents = [
            Content("function_approval_response", id=request_id, approved=True) for request_id in body["approve"]
        ]
        contents += [Content.from_function_result(call_id, result="found") for call_id in body["results"]]
        return ParsedHostedAgentRequest[Any](messages=[Message("user", contents)], options={}, stream=stream)

    host = build_host(InvocationsHostServer, source=agent, parse_input=parse)
    return host, executed, cast(ScriptedToolClient, agent.client)


@STREAM_MODES
async def test_batch_of_an_approval_and_a_caller_run_tool_is_answered_together(stream: bool) -> None:
    host, executed, client = _mixed_batch_host(stream)
    paused = await invoke_agent(host, body={"prompt": "clean up"})
    approval, call = paused.requests
    assert (approval["data"]["type"], call["data"]["type"]) == ("function_approval_request", "function_call")

    answered = await invoke_agent(host, body={"approve": [approval["request_id"]], "results": [call["request_id"]]})

    # The result of the caller's tool is not new input, so it can travel with the decision.
    assert answered.error is None and answered.text == "Both done."
    assert answered.requests == []
    assert executed == ["delete_file:/tmp/a"]
    assert len(client.calls) == 2


@STREAM_MODES
async def test_turn_that_leaves_an_approval_pending_sends_its_request_again(stream: bool) -> None:
    host, executed, client = _mixed_batch_host(stream)
    paused = await invoke_agent(host, body={"prompt": "clean up"})
    approval, call = paused.requests

    partial = await invoke_agent(host, body={"approve": [], "results": [call["request_id"]]})

    # The agent still waits for the decision. The caller sees that, with the ID that it already holds.
    assert partial.error is None and partial.done
    assert [(frame["request_id"], frame["data"]["type"]) for frame in partial.requests] == [
        (approval["request_id"], "function_approval_request")
    ]
    assert executed == [] and len(client.calls) == 1
    answered = await invoke_agent(host, body={"approve": [approval["request_id"]], "results": []})
    assert answered.error is None and answered.text == "Both done."
    assert executed == ["delete_file:/tmp/a"]


@STREAM_MODES
async def test_pause_that_the_host_cannot_send_is_not_recorded_in_the_session(stream: bool) -> None:
    lookup = FunctionTool(name="lookup", description="lookup", input_model={"type": "object", "properties": {}})
    client = ScriptedToolClient([[tool_call("lookup", "call-1")], [Content.from_text("Hello.")]])
    host = build_host(InvocationsHostServer, source=Agent(client=client, name="agent", tools=[lookup]))

    failed = await invoke_agent(host, "look", stream=stream)
    assert failed.error is not None and failed.error["code"] == "invalid_agent_output"

    # A recorded pause would wait for a tool result that this host can never accept.
    following = await invoke_agent(host, "hello", stream=stream)
    assert following.error is None and following.text == "Hello."
    assert len(client.calls) == 2
    assert [message.text for message in client.calls[1]] == ["hello"]


@STREAM_MODES
async def test_no_request_frame_is_sent_when_the_session_is_not_saved(stream: bool) -> None:
    class FailingStore(SessionStore):
        async def set(self, session_id: str, session: AgentSession) -> None:
            raise RuntimeError("storage unavailable")

    class Provider(StoreProvider[SessionStore]):
        def get_store(self, **_: Any) -> SessionStore:
            return FailingStore()

    host, executed = _approval_host(agent_session_store_provider=Provider())

    failed = await invoke_agent(host, "delete /tmp/a", stream=stream)

    # A request ID that the session does not hold could never be answered.
    assert failed.error is not None and failed.error["code"] == "invocation_failed"
    assert failed.requests == [] and not failed.done and executed == []
    assert "apr_" not in failed.raw


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"messages": "hi", "responses": {"apr_1": {"approved": True}}}, "messages or responses, not both"),
        ({"responses": {}}, "non-empty object"),
        ({"responses": ["apr_1"]}, "non-empty object"),
        ({"responses": {"apr_1": True}}, "exactly one boolean approved field"),
        ({"responses": {"apr_1": {"approved": "yes"}}}, "exactly one boolean approved field"),
        ({"responses": {"apr_1": {"approved": True, "arguments": "{}"}}}, "exactly one boolean approved field"),
        ({"responses": {"": {"approved": True}}}, "non-empty request ID"),
    ],
)
async def test_default_parser_rejects_a_malformed_reply_body(body: dict[str, Any], message: str) -> None:
    host, executed = _approval_host()

    rejected = await invoke_agent(host, body=body)

    assert rejected.status_code == 400 and rejected.error is not None
    assert rejected.error["code"] == "invalid_request" and message in rejected.error["message"]
    assert executed == []
