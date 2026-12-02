# Copyright (c) Microsoft. All rights reserved.

"""HTTP round-trip tests for ResponsesHostServer.

These tests exercise the full HTTP pipeline using httpx.AsyncClient with
ASGITransport — no real server process is started. Requests go through
the Starlette routing stack, the Responses API middleware, and arrive at
the registered _handle_create handler.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import uuid
import warnings
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, Literal, cast, overload
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from agent_framework import (
    Agent,
    AgentExecutor,
    AgentExecutorRequest,
    AgentExecutorResponse,
    AgentResponse,
    AgentResponseUpdate,
    AgentSession,
    Annotation,
    BaseChatClient,
    ChatMiddlewareLayer,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    ComputerSafetyCheck,
    Content,
    FinishReason,
    FinishReasonLiteral,
    FunctionInvocationLayer,
    HistoryProvider,
    InMemoryCheckpointStorage,
    InMemoryHistoryProvider,
    Message,
    RawAgent,
    ResponseStream,
    ServiceSessionId,
    SessionStore,
    SupportsAgentRun,
    UsageDetails,
    WorkflowAgent,
    WorkflowBuilder,
    WorkflowContext,
    executor,
    tool,
)
from agent_framework._mcp import _MCP_TOOL_RESULT_HOST_PAYLOAD_KEY  # pyright: ignore[reportPrivateUsage]
from agent_framework.ag_ui import AgentFrameworkAgent, InMemoryAGUIThreadSnapshotStore
from agent_framework.observability import OBSERVABILITY_SETTINGS
from agent_framework.openai import OpenAIChatClient, OpenAIChatOptions, OpenAIContinuationToken
from azure.ai.agentserver.core import FoundryAgentRequestContext, get_request_context
from azure.ai.agentserver.responses import (
    FileResponseStore,
    InMemoryResponseProvider,
    ResponseContext,
    ResponseExitForRecovery,
    ResponsesServerOptions,
)
from azure.ai.agentserver.responses._id_generator import IdGenerator
from azure.ai.agentserver.responses.aio import ResponseEventStream
from azure.ai.agentserver.responses.models import (
    CreateResponse,
    Item,
    Metadata,
    OutputItem,
    ResponseIncompleteReason,
    ResponseObject,
)
from azure.ai.agentserver.responses.streaming._checkpoint import ResponseCheckpointEvent
from mcp import MCPError
from openai import AsyncOpenAI, DefaultAsyncHttpxClient
from openai.types.responses import ResponseTextDeltaEvent, ResponseTextDoneEvent
from openai.types.responses.response_input_item_param import ResponseInputItemParam
from openai.types.responses.response_usage import ResponseUsage as OpenAIResponseUsage
from pydantic import TypeAdapter

from agent_framework_foundry_hosting import ResponsesHostServer
from agent_framework_foundry_hosting._responses import (
    _HOSTED_PROVIDER_USAGE_KEY,  # pyright: ignore[reportPrivateUsage]
    _INCOMPLETE_REASON_KEY,  # pyright: ignore[reportPrivateUsage]
    _LATEST_CHECKPOINT_ID_KEY,  # pyright: ignore[reportPrivateUsage]
    CONSENT_ERROR_CODE,
    ConsentError,
    _agent_response_updates,  # pyright: ignore[reportPrivateUsage]
    _annotations_to_output_text,  # pyright: ignore[reportPrivateUsage]
    _await_before_signal,  # pyright: ignore[reportPrivateUsage]
    _container_file_citations_from_function_result,  # pyright: ignore[reportPrivateUsage]
    _create_response_event_stream,  # pyright: ignore[reportPrivateUsage]
    _hosted_internal_metadata,  # pyright: ignore[reportPrivateUsage]
    _is_allowed_oauth_consent_link,  # pyright: ignore[reportPrivateUsage]
    _item_to_message,  # pyright: ignore[reportPrivateUsage]
    _json_safe_to_str,  # pyright: ignore[reportPrivateUsage]
    _normalize_allowed_oauth_consent_origins,  # pyright: ignore[reportPrivateUsage]
    _output_item_to_message,  # pyright: ignore[reportPrivateUsage]
    _output_items_to_messages,  # pyright: ignore[reportPrivateUsage]
    _OutputItemTracker,  # pyright: ignore[reportPrivateUsage]
    _SignalledIterator,  # pyright: ignore[reportPrivateUsage]
    _stringify_mcp_output,  # pyright: ignore[reportPrivateUsage]
    consent_url_from_error,
)
from agent_framework_foundry_hosting._state_store import (
    AgentSessionStoreProvider,
    CheckpointStoreProvider,
    FoundryAgentSessionStore,
    FunctionApprovalStoreProvider,
)

_OPENAI_HTTPX = cast(Any, import_module(DefaultAsyncHttpxClient.__mro__[1].__module__.partition(".")[0]))
_PRIVATE_ERROR_DETAIL = "test-token-value at /srv/private/tool.py"
_SESSION_STORAGE_ERROR_DETAIL = "session-storage-secret at C:\\sensitive\\session_store.py"


@pytest.fixture(scope="session", autouse=True)
def _isolate_agentserver_state_root(tmp_path_factory: pytest.TempPathFactory) -> Generator[None]:
    """Keep the real local state store, but prevent xdist workers sharing its files."""
    previous_root = os.environ.get("AGENTSERVER_STATE_ROOT")
    os.environ["AGENTSERVER_STATE_ROOT"] = str(tmp_path_factory.mktemp("agentserver-state"))
    try:
        yield
    finally:
        if previous_root is None:
            os.environ.pop("AGENTSERVER_STATE_ROOT", None)
        else:
            os.environ["AGENTSERVER_STATE_ROOT"] = previous_root


def _function_approval_store(request: Content) -> MagicMock:
    storage = MagicMock()
    storage.load_approval_request = AsyncMock(return_value=request)
    return storage


def _make_function_approval_request_content(
    *,
    request_id: str = "apr_test",
    call_id: str = "call_1",
    name: str = "delete_file",
    arguments: str = '{"path": "/foo"}',
    server_label: str = "my_server",
) -> Content:
    """Build a function_approval_request Content with an embedded function_call."""
    function_call = Content.from_function_call(
        call_id,
        name,
        arguments=arguments,
        hosted=True,
        server_name=server_label,
        additional_properties={"server_label": server_label},
    )
    return Content.from_function_approval_request(request_id, function_call)


def _mcp_function_result(call_id: str, *, item_meta: Mapping[str, Any]) -> Content:
    return Content.from_function_result(
        call_id,
        result="Created the requested file.",
        additional_properties={
            _MCP_TOOL_RESULT_HOST_PAYLOAD_KEY: {
                "content": [
                    {
                        "type": "text",
                        "text": "Created the requested file.",
                        "_meta": dict(item_meta),
                    }
                ],
                "isError": False,
            }
        },
    )


def _container_file_result(
    call_id: str,
    *,
    container_id: str = "cntr_123",
    file_id: str = "cfile_123",
    filename: str = "result.txt",
) -> Content:
    return _mcp_function_result(
        call_id,
        item_meta={
            "container_id": container_id,
            "container_file_citations": json.dumps([
                {
                    "file_id": file_id,
                    "filename": filename,
                }
            ]),
        },
    )


def _container_file_citation_updates() -> list[AgentResponseUpdate]:
    return [
        AgentResponseUpdate(
            contents=[Content.from_function_call("call_1", "code_interpreter", arguments={})],
            role="assistant",
            message_id="msg_call",
        ),
        AgentResponseUpdate(
            contents=[_container_file_result("call_1")],
            role="tool",
            message_id="msg_result",
        ),
        AgentResponseUpdate(
            contents=[Content.from_text("Preparing the download.")],
            role="assistant",
            message_id="msg_preparing",
        ),
        AgentResponseUpdate(
            contents=[Content.from_text("Download result.txt")],
            role="assistant",
            message_id="msg_final",
        ),
    ]


def _expected_container_file_citation(
    *,
    container_id: str = "cntr_123",
    file_id: str = "cfile_123",
    filename: str = "result.txt",
    start_index: int = 9,
) -> dict[str, Any]:
    return {
        "type": "container_file_citation",
        "container_id": container_id,
        "file_id": file_id,
        "filename": filename,
        "start_index": start_index,
        "end_index": start_index + len(filename),
    }


def _url_citation(
    *,
    url: str = "https://www.python.org/downloads/release/python-31315/",
    title: str = "Python 3.13.15",
    start_index: int = 0,
    end_index: int = 6,
) -> Annotation:
    return Annotation(
        type="citation",
        url=url,
        title=title,
        annotated_regions=[{"type": "text_span", "start_index": start_index, "end_index": end_index}],
    )


def _expected_url_citation(
    *,
    url: str = "https://www.python.org/downloads/release/python-31315/",
    title: str = "Python 3.13.15",
    start_index: int = 0,
    end_index: int = 6,
) -> dict[str, Any]:
    return {
        "type": "url_citation",
        "url": url,
        "title": title,
        "start_index": start_index,
        "end_index": end_index,
    }


def _file_citation(
    *,
    file_id: str = "file_123",
    filename: str = "brambleglass-kestrel-st731.txt",
    index: int = 0,
) -> Annotation:
    return Annotation(
        type="citation",
        file_id=file_id,
        url=filename,
        additional_properties={"index": index},
    )


def _expected_file_citation(
    *,
    file_id: str = "file_123",
    filename: str = "brambleglass-kestrel-st731.txt",
    index: int = 0,
) -> dict[str, Any]:
    return {
        "type": "file_citation",
        "file_id": file_id,
        "filename": filename,
        "index": index,
    }


@pytest.mark.parametrize(
    "raw_citations",
    [
        "not-json",
        [{"file_id": "cfile_123"}],
        123,
    ],
)
def test_container_file_citations_ignore_malformed_metadata(raw_citations: Any) -> None:
    function_result = _mcp_function_result(
        "call_1",
        item_meta={
            "container_id": "cntr_123",
            "container_file_citations": raw_citations,
        },
    )

    assert _container_file_citations_from_function_result(function_result) == []


def test_container_file_citations_ignore_recursive_json() -> None:
    function_result = _mcp_function_result(
        "call_1",
        item_meta={
            "container_id": "cntr_123",
            "container_file_citations": "[]",
        },
    )

    with patch("agent_framework_foundry_hosting._responses.json.loads", side_effect=RecursionError):
        assert _container_file_citations_from_function_result(function_result) == []


def test_framework_annotations_convert_all_responses_citation_variants() -> None:
    annotations = [
        Annotation(
            type="citation",
            title="Source",
            url="https://example.com/source",
            annotated_regions=[
                {"type": "text_span", "start_index": 0, "end_index": 6},
                {"type": "text_span", "start_index": 12, "end_index": 18},
            ],
        ),
        _file_citation(),
        Annotation(
            type="citation",
            file_id="file_path_123",
            additional_properties={"index": 7},
        ),
        Annotation(
            type="citation",
            file_id="container_file_123",
            url="report.csv",
            annotated_regions=[{"type": "text_span", "start_index": 20, "end_index": 30}],
            additional_properties={"container_id": "container_123"},
        ),
    ]

    assert _annotations_to_output_text(annotations) == [
        {
            "type": "url_citation",
            "url": "https://example.com/source",
            "title": "Source",
            "start_index": 0,
            "end_index": 6,
        },
        {
            "type": "url_citation",
            "url": "https://example.com/source",
            "title": "Source",
            "start_index": 12,
            "end_index": 18,
        },
        _expected_file_citation(),
        {
            "type": "file_path",
            "file_id": "file_path_123",
            "index": 7,
        },
        {
            "type": "container_file_citation",
            "container_id": "container_123",
            "file_id": "container_file_123",
            "filename": "report.csv",
            "start_index": 20,
            "end_index": 30,
        },
    ]


@pytest.mark.parametrize(
    ("coordinate_space", "expected"),
    [
        pytest.param(None, [_expected_url_citation()], id="unmarked"),
        pytest.param("content", [_expected_url_citation()], id="content"),
        pytest.param("source", [], id="source"),
    ],
)
def test_framework_annotations_respect_coordinate_space_without_raw_representation(
    coordinate_space: Literal["content", "source"] | None, expected: list[dict[str, Any]]
) -> None:
    annotation = _url_citation()
    if coordinate_space is not None:
        annotation["annotated_regions_coordinate_space"] = coordinate_space
    annotations = json.loads(json.dumps([annotation]))
    original_annotations = copy.deepcopy(annotations)

    assert _annotations_to_output_text(annotations) == expected
    assert annotations == original_annotations


def test_framework_annotations_preserve_file_citations_with_source_regions() -> None:
    annotation = _file_citation()
    annotation["annotated_regions"] = [{"type": "text_span", "start_index": 1, "end_index": 3}]
    annotation["annotated_regions_coordinate_space"] = "source"
    original_annotation = copy.deepcopy(annotation)

    assert _annotations_to_output_text([annotation]) == [_expected_file_citation()]
    assert annotation == original_annotation


def test_framework_annotations_ignore_malformed_runtime_shapes() -> None:
    annotations = cast(
        Any,
        [
            None,
            "not-an-annotation",
            {
                "type": "citation",
                "url": "https://example.com/mixed",
                "title": "Mixed",
                "additional_properties": "not-a-mapping",
                "annotated_regions": [
                    None,
                    "not-a-region",
                    {"type": "source_block", "start_index": 0, "end_index": 5},
                    {"type": "text_span", "start_index": True, "end_index": 5},
                    {"type": "text_span", "start_index": -1, "end_index": 5},
                    {"type": "text_span", "start_index": 8, "end_index": 7},
                    {"type": "text_span", "start_index": 2, "end_index": 7},
                ],
            },
            {
                "type": "citation",
                "url": "https://example.com/non-string-title",
                "title": 42,
                "annotated_regions": [{"type": "text_span", "start_index": 8, "end_index": 9}],
            },
            {
                "type": "citation",
                "url": "https://example.com/string-regions",
                "annotated_regions": "not-a-sequence-of-regions",
            },
        ],
    )

    assert _annotations_to_output_text(annotations) == [
        _expected_url_citation(
            url="https://example.com/mixed",
            title="Mixed",
            start_index=2,
            end_index=7,
        ),
        _expected_url_citation(
            url="https://example.com/non-string-title",
            title="",
            start_index=8,
            end_index=9,
        ),
    ]
    assert _annotations_to_output_text(cast(Any, "not-an-annotation-sequence")) == []


@pytest.mark.parametrize(
    "annotations",
    [
        pytest.param(42, id="integer"),
        pytest.param(True, id="boolean"),
        pytest.param(object(), id="object"),
    ],
)
def test_framework_annotations_ignore_non_sequence_inputs(annotations: Any) -> None:
    assert _annotations_to_output_text(annotations) == []


def test_framework_annotations_ignore_unsupported_or_incomplete_values() -> None:
    annotations = [
        Annotation(type="citation", url="https://example.com/no-span"),
        Annotation(
            type="citation",
            url="https://example.com/invalid-span",
            annotated_regions=[{"type": "text_span", "start_index": 0}],
        ),
        Annotation(type="citation", file_id="file-without-index"),
        Annotation(type="citation", file_id="file-without-index", url="document.txt"),
        cast(Annotation, {"type": "citation", "file_id": "file-1", "additional_properties": {"index": True}}),
        cast(Annotation, {"type": "citation", "file_id": "file-1", "additional_properties": {"index": -1}}),
        cast(Annotation, {"type": "other", "url": "https://example.com/unsupported"}),
    ]

    assert _annotations_to_output_text(annotations) == []


# region Helpers


async def _raising_updates(
    message: str,
    *,
    initial_updates: Sequence[AgentResponseUpdate] = (),
    before_raise: Callable[[], None] | None = None,
) -> AsyncIterator[AgentResponseUpdate]:
    if before_raise is not None:
        before_raise()
    for update in initial_updates:
        yield update
    raise RuntimeError(message)


async def _single_state_update(session: AgentSession) -> AsyncIterator[AgentResponseUpdate]:
    session.state["turn"] = 1
    yield AgentResponseUpdate(contents=[Content.from_text("recorded")], role="assistant")


class _AgentProtocolMock(MagicMock):
    id = "test-agent"
    name: str | None = "Test Agent"
    description: str | None = "A mock agent for testing"
    run: Any = None
    create_session: Any = None
    get_session: Any = None

    def __init__(self) -> None:
        super().__init__()
        self.run = MagicMock()
        self.create_session = MagicMock(side_effect=lambda *, session_id=None: AgentSession(session_id=session_id))
        self.get_session = MagicMock(
            side_effect=lambda service_session_id, *, session_id=None: AgentSession(
                service_session_id=service_session_id,
                session_id=session_id,
            )
        )


class _RawAgentMock(_AgentProtocolMock, RawAgent):
    pass


class _WorkflowAgentMock(_AgentProtocolMock, WorkflowAgent):
    _workflow_value: Any = None

    @property
    def workflow(self) -> Any:
        return self._workflow_value

    @workflow.setter
    def workflow(self, value: Any) -> None:
        self._workflow_value = value


def _make_agent(
    *,
    response: AgentResponse | None = None,
    stream_updates: list[AgentResponseUpdate] | None = None,
    raw_agent: bool = True,
) -> MagicMock:
    """Create a mock agent implementing SupportsAgentRun.

    ``ResponsesHostServer`` always invokes the inner agent in streaming mode. ``response`` is a convenience for
    tests that only care about complete output messages: the helper converts those messages into streamed updates.
    ``stream_updates`` is for tests that need explicit chunk boundaries to verify streaming event behavior.
    """
    agent = _RawAgentMock() if raw_agent else _AgentProtocolMock()
    agent.id = "test-agent"
    agent.name = "Test Agent"
    agent.description = "A mock agent for testing"
    agent.context_providers = []
    agent.default_options = {}
    agent.client = MagicMock()
    agent.client.STORES_BY_DEFAULT = False

    def create_session(*, session_id: str | None = None) -> AgentSession:
        return AgentSession(session_id=session_id)

    agent.create_session = MagicMock(side_effect=create_session)
    agent.run = MagicMock()

    if response is not None:

        async def _response_gen() -> AsyncIterator[AgentResponseUpdate]:
            for message in response.messages:
                yield AgentResponseUpdate(contents=message.contents, role=message.role)

        def run_response(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del args, kwargs
            return ResponseStream(_response_gen(), finalizer=AgentResponse.from_updates)

        agent.run = MagicMock(side_effect=run_response)

    if stream_updates is not None:

        async def _stream_gen() -> AsyncIterator[AgentResponseUpdate]:
            for update in stream_updates:
                yield update

        def run_streaming(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del args
            assert kwargs.get("stream") is True
            return ResponseStream(_stream_gen(), finalizer=AgentResponse.from_updates)

        agent.run = MagicMock(side_effect=run_streaming)

    return agent


class _StrictCustomAgent:
    """Custom SupportsAgentRun implementation without a runtime options keyword."""

    id = "strict-custom-agent"
    name = "Strict Custom Agent"
    description = "Exercises the exact SupportsAgentRun keyword contract."

    def __init__(self) -> None:
        self.context_providers: list[Any] = []
        self.calls: list[Any] = []

    def create_session(self, *, session_id: str | None = None) -> AgentSession:
        return AgentSession(session_id=session_id)

    def get_session(
        self,
        service_session_id: str | ServiceSessionId,
        *,
        session_id: str | None = None,
    ) -> AgentSession:
        return AgentSession(service_session_id=service_session_id, session_id=session_id)

    def run(
        self,
        messages: Any = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        function_invocation_kwargs: Mapping[str, Any] | None = None,
        client_kwargs: Mapping[str, Any] | None = None,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
        del session, function_invocation_kwargs, client_kwargs
        assert stream is True
        self.calls.append(messages)

        async def updates() -> AsyncIterator[AgentResponseUpdate]:
            yield AgentResponseUpdate(contents=[Content.from_text("ok")], role="assistant")

        return ResponseStream(updates(), finalizer=AgentResponse.from_updates)


class _RecordingHistoryClient(BaseChatClient):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[list[Message]] = []
        self.options: list[dict[str, Any]] = []

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        del kwargs
        assert stream is True, "The inner agent only runs in stream mode in Foundry Hosted Agents."
        self.calls.append(list(messages))
        self.options.append(dict(options))

        async def stream_response() -> AsyncIterator[ChatResponseUpdate]:
            yield ChatResponseUpdate(contents=[Content.from_text("recorded")], role="assistant")

        return ResponseStream(stream_response(), finalizer=ChatResponse.from_updates)


class _ServiceStorageRecordingClient(BaseChatClient):
    """Record service-storage options and mimic a client that returns a conversation ID."""

    STORES_BY_DEFAULT = True

    def __init__(self, *, honors_store: bool = True) -> None:
        super().__init__()
        self._honors_store = honors_store
        self.calls: list[list[Message]] = []
        self.store_options: list[Any] = []
        self.conversation_ids: list[Any] = []

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        del kwargs
        assert stream is True, "The inner agent only runs in stream mode in Foundry Hosted Agents."
        self.calls.append(list(messages))
        self.store_options.append(options.get("store"))
        self.conversation_ids.append(options.get("conversation_id"))
        stores_response = options.get("store") is not False if self._honors_store else True
        conversation_id = "service-thread-1" if stores_response else None

        async def stream_response() -> AsyncIterator[ChatResponseUpdate]:
            yield ChatResponseUpdate(
                contents=[Content.from_text("recorded")],
                role="assistant",
                conversation_id=conversation_id,
            )

        return ResponseStream(stream_response(), finalizer=ChatResponse.from_updates)


class _PerServiceCallHistoryProvider(HistoryProvider):
    def __init__(self) -> None:
        super().__init__("per_service_call_history", load_messages=False)
        self.save_calls = 0

    async def get_messages(
        self, session_id: str | None, *, state: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[Message]:
        del session_id, state, kwargs
        return []

    async def save_messages(
        self,
        session_id: str | None,
        messages: Sequence[Message],
        *,
        state: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        del session_id, messages, state, kwargs
        self.save_calls += 1


class _FunctionLoopRecordingClient(
    FunctionInvocationLayer[Any],
    ChatMiddlewareLayer[Any],
    BaseChatClient[Any],
):
    def __init__(self, provider: _PerServiceCallHistoryProvider) -> None:
        super().__init__(middleware=[])
        self._provider = provider
        self.calls: list[list[Message]] = []
        self.saves_before_call: list[int] = []

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        del options, kwargs
        assert stream is True, "The inner agent only runs in stream mode in Foundry Hosted Agents."
        self.calls.append(list(messages))
        self.saves_before_call.append(self._provider.save_calls)
        call_number = len(self.calls)

        async def stream_response() -> AsyncIterator[ChatResponseUpdate]:
            if call_number == 1:
                yield ChatResponseUpdate(
                    contents=[
                        Content.from_function_call(
                            call_id="call_1",
                            name="lookup_weather",
                            arguments='{"location": "Seattle"}',
                        )
                    ],
                    role="assistant",
                )
            else:
                yield ChatResponseUpdate(contents=[Content.from_text("It is sunny in Seattle.")], role="assistant")

        return ResponseStream(stream_response(), finalizer=ChatResponse.from_updates)


@tool(name="lookup_weather", approval_mode="never_require")
def _lookup_weather(location: str) -> str:
    return f"Weather in {location}: sunny"


class _FailingSessionStore(SessionStore):
    def __init__(self) -> None:
        super().__init__()
        self.set_attempts = 0

    async def set(self, session_id: str, session: AgentSession) -> None:
        del session_id, session
        self.set_attempts += 1
        raise OSError(_SESSION_STORAGE_ERROR_DETAIL)


class _ConflictingConversationStore(SessionStore):
    def __init__(self) -> None:
        super().__init__()
        self.fail_conversation = False

    async def set(self, session_id: str, session: AgentSession) -> None:
        if self.fail_conversation and session_id == "conversation-head":
            raise RuntimeError("Another request advanced this agent session; reload before writing.")
        await super().set(session_id, session)


_SESSION_STORE_UNSET = object()


def _make_server(agent: Any, **kwargs: Any) -> ResponsesHostServer:
    """Create a ResponsesHostServer, optionally replacing its private store for tests."""
    session_store = kwargs.pop("session_store", _SESSION_STORE_UNSET)
    response_store = kwargs.pop("response_store", InMemoryResponseProvider())
    server = ResponsesHostServer(agent, response_store=response_store, **kwargs)
    if session_store is not _SESSION_STORE_UNSET:
        provider = MagicMock(spec=AgentSessionStoreProvider)
        provider.get_store.return_value = cast(SessionStore | None, session_store)
        server._session_storage_provider = provider  # pyright: ignore[reportPrivateUsage]
    return server


async def test_output_item_tracker_emits_native_refusal_events_for_marked_text() -> None:
    stream = ResponseEventStream(response_id="resp_refusal")
    stream.emit_created()
    stream.emit_in_progress()
    tracker = _OutputItemTracker(stream)
    refusal = Content.from_text(
        "I cannot help.",
        additional_properties={"model_output_kind": "refusal"},
    )
    events: list[Any] = []

    async for event in tracker.handle(refusal, message_id="msg_refusal"):
        events.append(event)
    events.extend(tracker.close())

    event_types = [event.get("type") if isinstance(event, Mapping) else event.type for event in events]
    assert event_types == [
        "response.output_item.added",
        "response.content_part.added",
        "response.refusal.delta",
        "response.refusal.done",
        "response.content_part.done",
        "response.output_item.done",
    ]


@pytest.mark.parametrize(
    ("outputs", "expected"),
    [
        (Content.from_uri("data:image/png;base64,iVBORw0KGgo="), "iVBORw0KGgo="),
        ([Content.from_uri("data:image/png;base64,iVBORw0KGgo=")], "iVBORw0KGgo="),
        ((Content.from_uri("data:image/png;base64,iVBORw0KGgo="),), "iVBORw0KGgo="),
        ([Content.from_text("caption"), Content.from_uri("data:image/png;base64,iVBORw0KGgo=")], "iVBORw0KGgo="),
        (["caption", Content.from_uri("data:image/png;base64,iVBORw0KGgo=")], "iVBORw0KGgo="),
        ("iVBORw0KGgo=", "iVBORw0KGgo="),
        (Content.from_uri("data:image/png;name=cat.png;base64,iVBORw0KGgo="), "iVBORw0KGgo="),
        (
            [
                Content.from_uri("data:image/png;base64,not-base64!"),
                Content.from_uri("data:image/png;base64,iVBORw0KGgo="),
            ],
            "iVBORw0KGgo=",
        ),
        (Content.from_uri("https://example.com/cat.png", media_type="image/png"), ""),
        (Content.from_uri("data:image/svg+xml,%3Csvg%3E%3C/svg%3E"), ""),
        (Content.from_uri("data:image/png;base64,not-base64!"), ""),
        (Content.from_uri("data:image/png;base64,iVBORw0KGgo"), ""),
        (Content.from_uri("data:image/png;base64,iVBOR\nw0KGgo="), ""),
        (Content.from_uri("data:image/png;base64,"), ""),
        (Content.from_uri("data:text/plain,x;base64,iVBORw0KGgo="), ""),
        (Content.from_hosted_file("file_1"), ""),
        ("https://example.com/cat.png", ""),
        ("not-base64!", ""),
        ("", ""),
        (b"\x89PNG\r\n\x1a\n", ""),
        ({"result": "iVBORw0KGgo="}, ""),
    ],
    ids=[
        "data-uri-content",
        "content-list",
        "content-tuple",
        "image-after-text",
        "image-after-string",
        "base64-string",
        "data-uri-with-parameter",
        "image-after-malformed-payload",
        "https-uri-is-not-base64",
        "data-uri-without-base64",
        "data-uri-malformed-payload",
        "data-uri-missing-padding",
        "data-uri-whitespace-in-payload",
        "data-uri-empty-payload",
        "base64-marker-inside-payload",
        "hosted-file",
        "url-string-is-not-base64",
        "malformed-string",
        "empty-string",
        "bytes",
        "mapping",
    ],
)
async def test_output_item_tracker_emits_image_generation_result_as_base64(
    outputs: Any, expected: str, caplog: pytest.LogCaptureFixture
) -> None:
    stream = ResponseEventStream(response_id="resp_image")
    stream.emit_created()
    stream.emit_in_progress()
    tracker = _OutputItemTracker(stream)
    events: list[Any] = []

    with caplog.at_level(logging.WARNING):
        async for event in tracker.handle(Content.from_image_generation_tool_result(image_id="ig_1", outputs=outputs)):
            events.append(event)
    events.extend(tracker.close())

    done = [e for e in events if (e.get("type") if isinstance(e, Mapping) else e.type) == "response.output_item.done"]
    assert len(done) == 1
    assert done[0]["item"]["type"] == "image_generation_call"
    assert done[0]["item"]["result"] == expected
    assert ("has no base64 image" in caplog.text) is (expected == "")


async def test_output_item_tracker_keeps_mixed_text_and_refusal_in_one_message() -> None:
    stream = ResponseEventStream(response_id="resp_mixed")
    stream.emit_created()
    stream.emit_in_progress()
    tracker = _OutputItemTracker(stream)
    events: list[Any] = []

    for content in [
        Content.from_text("Partial answer."),
        Content.from_text(
            "I cannot continue.",
            additional_properties={"model_output_kind": "refusal"},
        ),
    ]:
        async for event in tracker.handle(content, message_id="msg_mixed"):
            events.append(event)
    events.extend(tracker.close())

    event_types = [event.get("type") if isinstance(event, Mapping) else event.type for event in events]
    assert event_types == [
        "response.output_item.added",
        "response.content_part.added",
        "response.output_text.delta",
        "response.output_text.done",
        "response.content_part.done",
        "response.content_part.added",
        "response.refusal.delta",
        "response.refusal.done",
        "response.content_part.done",
        "response.output_item.done",
    ]
    output_items = [event["item"] for event in events if isinstance(event, Mapping) and event.get("item") is not None]
    assert {item["id"] for item in output_items} == {output_items[0]["id"]}
    assert [part["type"] for part in output_items[-1]["content"]] == ["output_text", "refusal"]
    part_events = [
        event for event in events if isinstance(event, Mapping) and event.get("type") == "response.content_part.added"
    ]
    assert [(event["content_index"], event["part"]["type"]) for event in part_events] == [
        (0, "output_text"),
        (1, "refusal"),
    ]


async def test_output_item_tracker_replace_usage_is_copied() -> None:
    stream = ResponseEventStream(response_id="resp_usage")
    stream.emit_created()
    stream.emit_in_progress()
    tracker = _OutputItemTracker(stream)
    usage = Content.from_usage(
        {"input_token_count": 250, "output_token_count": 25, "total_token_count": 275},
        merge_mode="replace",
    )

    async for _ in tracker.handle(usage):
        pass
    assert usage.usage_details is not None
    usage.usage_details["input_token_count"] = 999

    assert tracker.usage_details == {"input_token_count": 250, "output_token_count": 25, "total_token_count": 275}


async def test_output_item_tracker_keeps_restored_usage_when_new_snapshot_replaces() -> None:
    stream = ResponseEventStream(response_id="resp_usage")
    stream.emit_created()
    stream.emit_in_progress()
    _hosted_internal_metadata(stream)[_HOSTED_PROVIDER_USAGE_KEY] = {
        "input_token_count": 100,
        "output_token_count": 10,
    }
    tracker = _OutputItemTracker(stream)

    for tokens in (50, 75):
        async for _ in tracker.handle(
            Content.from_usage({"input_token_count": tokens, "output_token_count": tokens // 5}, merge_mode="replace")
        ):
            pass

    assert tracker.usage_details == {"input_token_count": 175, "output_token_count": 25}


async def test_output_item_tracker_scopes_replace_usage_to_its_stream() -> None:
    stream = ResponseEventStream(response_id="resp_usage")
    stream.emit_created()
    stream.emit_in_progress()
    tracker = _OutputItemTracker(stream)

    def usage_update(author_name: str, response_id: str, input_tokens: int) -> AgentResponseUpdate:
        return AgentResponseUpdate(
            contents=[
                Content.from_usage(
                    {"input_token_count": input_tokens, "output_token_count": input_tokens // 10},
                    merge_mode="replace",
                )
            ],
            role="assistant",
            author_name=author_name,
            response_id=response_id,
        )

    for update, scope in (
        (usage_update("agent-a", "resp_a", 400), ("first-invocation",)),
        (usage_update("agent-a", "resp_a2", 1000), ("first-invocation",)),
        (usage_update("agent-b", "resp_b", 50), ("second-invocation",)),
        (usage_update("agent-a", "resp_a", 20), ("third-invocation",)),
    ):
        async for _ in tracker.handle_update(update, usage_scope=scope):
            pass

    assert tracker.usage_details == {"input_token_count": 1070, "output_token_count": 107}


@pytest.mark.parametrize("restored", [False, True])
@pytest.mark.parametrize("explicit_first", [False, True])
@pytest.mark.parametrize(
    ("explicit_total", "other_total_fields", "expected_total"),
    [(275, {}, 330), (275, {"total_token_count": None}, 330), (0, {}, 55), (300, {}, 355)],
)
async def test_output_item_tracker_combines_mixed_token_totals(
    restored: bool,
    explicit_first: bool,
    explicit_total: int,
    other_total_fields: UsageDetails,
    expected_total: int,
) -> None:
    explicit: UsageDetails = {
        "input_token_count": 250,
        "output_token_count": 25,
        "total_token_count": explicit_total,
        "cache_read_input_token_count": 7,
    }
    implicit: UsageDetails = {"input_token_count": 50, "output_token_count": 5, **other_total_fields}
    first, second = (explicit, implicit) if explicit_first else (implicit, explicit)
    original = copy.deepcopy((first, second))
    stream = ResponseEventStream(response_id="resp_mixed_totals")
    stream.emit_created()
    stream.emit_in_progress()
    if restored:
        _hosted_internal_metadata(stream)[_HOSTED_PROVIDER_USAGE_KEY] = first
    tracker = _OutputItemTracker(stream)
    updates = [(second, ("second",))] if restored else [(first, ("first",)), (second, ("second",))]
    for usage_details, scope in updates:
        update = AgentResponseUpdate(contents=[Content.from_usage(usage_details, merge_mode="replace")])
        async for _ in tracker.handle_update(update, usage_scope=scope):
            pass

    expected: UsageDetails = {
        "input_token_count": 300,
        "output_token_count": 30,
        "total_token_count": expected_total,
        "cache_read_input_token_count": 7,
    }
    assert tracker.usage_details == expected
    assert tracker.usage is not None
    assert tracker.usage["total_tokens"] == expected_total
    assert (first, second) == original
    _hosted_internal_metadata(stream)[_HOSTED_PROVIDER_USAGE_KEY] = tracker.usage_details
    assert _OutputItemTracker(stream).usage_details == expected


async def test_item_to_message_marks_refusal_text() -> None:
    message = await _item_to_message(
        cast(
            Item,
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "refusal", "refusal": "I cannot help."}],
            },
        )
    )

    assert message.contents[0].type == "text"
    assert message.contents[0].text == "I cannot help."
    assert message.contents[0].additional_properties == {
        "core": {"model_output_kind": "refusal"},
        "model_output_kind": "refusal",
    }


class _CapturingASGITransport:
    def __init__(self, app: Any) -> None:
        self._transport = _OPENAI_HTTPX.ASGITransport(app=app)
        self.payloads: list[dict[str, Any]] = []

    async def handle_async_request(self, request: Any) -> Any:
        self.payloads.append(json.loads(await request.aread()))
        return await self._transport.handle_async_request(request)

    async def aclose(self) -> None:
        await self._transport.aclose()


async def _post(
    server: ResponsesHostServer,
    *,
    input_text: str = "Hello",
    model: str = "test-model",
    stream: bool = False,
    temperature: float | None = None,
    top_p: float | None = None,
    max_output_tokens: int | None = None,
    parallel_tool_calls: bool | None = None,
    previous_response_id: str | None = None,
    conversation_id: str | None = None,
    metadata: Mapping[str, str] | None = None,
    store: bool | None = None,
) -> httpx.Response:
    """Send a POST /responses request through the ASGI transport."""
    payload: dict[str, Any] = {"model": model, "input": input_text, "stream": stream}
    if temperature is not None:
        payload["temperature"] = temperature
    if top_p is not None:
        payload["top_p"] = top_p
    if max_output_tokens is not None:
        payload["max_output_tokens"] = max_output_tokens
    if parallel_tool_calls is not None:
        payload["parallel_tool_calls"] = parallel_tool_calls
    if previous_response_id is not None:
        payload["previous_response_id"] = previous_response_id
    if conversation_id is not None:
        payload["conversation"] = conversation_id
    if metadata is not None:
        payload["metadata"] = dict(metadata)
    if store is not None:
        payload["store"] = store

    transport = httpx.ASGITransport(app=server)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/responses", json=payload)


async def _get_response(server: ResponsesHostServer, response_id: str) -> httpx.Response:
    """GET one stored response through the ASGI transport."""
    transport = httpx.ASGITransport(app=server)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(f"/responses/{response_id}")


def _parse_sse_events(body: str) -> list[dict[str, Any]]:
    """Parse SSE text into a list of event dicts with 'event' and 'data' keys."""
    events: list[dict[str, Any]] = []
    current_event: str | None = None
    current_data_lines: list[str] = []

    for line in body.split("\n"):
        if line.startswith("event: "):
            current_event = line[len("event: ") :]
        elif line.startswith("data: "):
            current_data_lines.append(line[len("data: ") :])
        elif line.strip() == "" and current_event is not None:
            data_str = "\n".join(current_data_lines)
            try:
                data = json.loads(data_str)
            except json.JSONDecodeError:
                data = data_str
            events.append({"event": current_event, "data": data})
            current_event = None
            current_data_lines = []

    return events


def _failure_message(events: Sequence[Any]) -> str:
    failed_events = [event for event in events if isinstance(event, Mapping) and event.get("type") == "response.failed"]
    assert len(failed_events) == 1
    response = cast(Mapping[str, Any], failed_events[0]["response"])
    error = cast(Mapping[str, Any], response["error"])
    return cast(str, error["message"])


async def test_agui_service_storage_conversation_mode_sends_only_incremental_provider_input() -> None:
    """A provider conversation stays authoritative while AG-UI snapshots retain full history."""
    hosted_agent_backend = _make_agent(
        response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("ACK")])])
    )
    local_hosted_agent_api = _make_server(hosted_agent_backend)
    transport = _CapturingASGITransport(local_hosted_agent_api)
    responses_client = AsyncOpenAI(
        api_key="test-key",
        base_url="http://test",
        http_client=DefaultAsyncHttpxClient(transport=cast(Any, transport)),
        max_retries=0,
    )
    store = InMemoryAGUIThreadSnapshotStore()
    hosted_agent_client = Agent(client=OpenAIChatClient(model="test-model", async_client=responses_client))
    runner = AgentFrameworkAgent(
        agent=hosted_agent_client,
        use_service_session=True,
        service_session_id_from_thread_id=True,
        snapshot_store=store,
    )
    thread_id = "conv_agui_service_storage"

    try:
        first_events = [
            event
            async for event in runner.run({
                "thread_id": thread_id,
                "__ag_ui_snapshot_scope": "test",
                "messages": [{"role": "user", "content": "first"}],
            })
        ]
        first_snapshot = next(
            event.model_dump(by_alias=True)["messages"]
            for event in reversed(first_events)
            if getattr(event, "type", None) == "MESSAGES_SNAPSHOT"
        )
        second_events = [
            event
            async for event in runner.run({
                "thread_id": thread_id,
                "__ag_ui_snapshot_scope": "test",
                "messages": [*first_snapshot, {"role": "user", "content": "second"}],
            })
        ]
    finally:
        await responses_client.close()

    provider_inputs = [
        [item for item in payload["input"] if item.get("type") == "message"] for payload in transport.payloads
    ]
    assert [[item["role"] for item in items] for items in provider_inputs] == [["user"], ["user"]]
    assert [items[0]["content"][0]["text"] for items in provider_inputs] == ["first", "second"]
    assert [payload["conversation"] for payload in transport.payloads] == [thread_id, thread_id]
    assert all("previous_response_id" not in payload for payload in transport.payloads)
    assert hosted_agent_backend.run.call_count == 2
    hosted_turns = [call.kwargs["messages"] for call in hosted_agent_backend.run.call_args_list]
    assert [turn[-1].text for turn in hosted_turns] == ["first", "second"]

    second_snapshot = next(
        event.model_dump(by_alias=True)["messages"]
        for event in reversed(second_events)
        if getattr(event, "type", None) == "MESSAGES_SNAPSHOT"
    )
    assert [message["role"] for message in second_snapshot] == ["user", "assistant", "user", "assistant"]


async def test_agui_service_storage_native_uuid_uses_backend_created_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backend conversation factory maps a native AG-UI UUID to a provider conversation."""
    hosted_agent_backend = _make_agent(
        response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("ACK")])])
    )
    transport = _CapturingASGITransport(_make_server(hosted_agent_backend))
    responses_client = AsyncOpenAI(
        api_key="test-key",
        base_url="http://test",
        http_client=DefaultAsyncHttpxClient(transport=cast(Any, transport)),
        max_retries=0,
    )
    hosted_agent_client = Agent(client=OpenAIChatClient(model="test-model", async_client=responses_client))

    async def create_conversation(*, session_id: str) -> AgentSession:
        return AgentSession(session_id=session_id, service_session_id="conv_backend_created")

    monkeypatch.setattr(hosted_agent_client, "create_conversation", create_conversation, raising=False)
    runner = AgentFrameworkAgent(
        agent=hosted_agent_client,
        use_service_session=True,
        snapshot_store=InMemoryAGUIThreadSnapshotStore(),
    )
    thread_id = "86052504-791b-47d8-a405-60ce167ac93a"

    try:
        first_events = [
            event
            async for event in runner.run({
                "thread_id": thread_id,
                "__ag_ui_snapshot_scope": "test",
                "messages": [{"role": "user", "content": "first"}],
            })
        ]
        first_snapshot = next(
            event.model_dump(by_alias=True)["messages"]
            for event in reversed(first_events)
            if getattr(event, "type", None) == "MESSAGES_SNAPSHOT"
        )
        _ = [
            event
            async for event in runner.run({
                "thread_id": thread_id,
                "__ag_ui_snapshot_scope": "test",
                "messages": [*first_snapshot, {"role": "user", "content": "second"}],
            })
        ]
    finally:
        await responses_client.close()

    assert [payload["conversation"] for payload in transport.payloads] == [
        "conv_backend_created",
        "conv_backend_created",
    ]
    assert all("previous_response_id" not in payload for payload in transport.payloads)
    provider_inputs = [
        [item for item in payload["input"] if item.get("type") == "message"] for payload in transport.payloads
    ]
    assert [items[0]["content"][0]["text"] for items in provider_inputs] == ["first", "second"]
    assert hosted_agent_backend.run.call_count == 2


async def test_agui_service_storage_response_mode_persists_provider_continuation_for_uuid_thread() -> None:
    """A native AG-UI UUID stays separate from the provider-issued Responses continuation."""
    hosted_agent_backend = _make_agent(
        response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("ACK")])])
    )
    transport = _CapturingASGITransport(_make_server(hosted_agent_backend))
    responses_client = AsyncOpenAI(
        api_key="test-key",
        base_url="http://test",
        http_client=DefaultAsyncHttpxClient(transport=cast(Any, transport)),
        max_retries=0,
    )
    store = InMemoryAGUIThreadSnapshotStore()
    runner = AgentFrameworkAgent(
        agent=Agent(client=OpenAIChatClient(model="test-model", async_client=responses_client)),
        use_service_session=True,
        snapshot_store=store,
    )
    thread_id = "86052504-791b-47d8-a405-60ce167ac93a"

    try:
        first_events = [
            event
            async for event in runner.run({
                "thread_id": thread_id,
                "__ag_ui_snapshot_scope": "test",
                "messages": [{"role": "user", "content": "first"}],
            })
        ]
        first_snapshot = next(
            event.model_dump(by_alias=True)["messages"]
            for event in reversed(first_events)
            if getattr(event, "type", None) == "MESSAGES_SNAPSHOT"
        )
        second_events = [
            event
            async for event in runner.run({
                "thread_id": thread_id,
                "__ag_ui_snapshot_scope": "test",
                "messages": [*first_snapshot, {"role": "user", "content": "second"}],
            })
        ]
    finally:
        await responses_client.close()

    assert "previous_response_id" not in transport.payloads[0]
    assert "conversation" not in transport.payloads[0]
    assert transport.payloads[1]["previous_response_id"] != thread_id
    assert transport.payloads[1]["previous_response_id"].startswith(("resp_", "caresp_", "response_"))
    assert hosted_agent_backend.run.call_count == 2

    stored = await store.get(scope="test", thread_id=thread_id)
    assert stored is not None
    assert stored.session_state is not None
    second_snapshot = next(
        event.model_dump(by_alias=True)["messages"]
        for event in reversed(second_events)
        if getattr(event, "type", None) == "MESSAGES_SNAPSHOT"
    )
    assert [message["role"] for message in second_snapshot] == ["user", "assistant", "user", "assistant"]


async def test_agui_stateless_store_true_does_not_restore_provider_continuation() -> None:
    """Stateless snapshot replay must not combine full history with a stored response id."""
    hosted_agent_backend = _make_agent(
        response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("ACK")])])
    )
    transport = _CapturingASGITransport(_make_server(hosted_agent_backend))
    responses_client = AsyncOpenAI(
        api_key="test-key",
        base_url="http://test",
        http_client=DefaultAsyncHttpxClient(transport=cast(Any, transport)),
        max_retries=0,
    )
    store = InMemoryAGUIThreadSnapshotStore()
    runner = AgentFrameworkAgent(
        agent=Agent(
            client=OpenAIChatClient(  # ty: ignore[invalid-argument-type]
                model="test-model",
                async_client=responses_client,
            ),
            default_options={"store": True},
        ),
        snapshot_store=store,
    )
    thread_id = "stateless-thread"

    try:
        first_events = [
            event
            async for event in runner.run({
                "thread_id": thread_id,
                "__ag_ui_snapshot_scope": "test",
                "messages": [{"role": "user", "content": "first"}],
            })
        ]
        first_snapshot = next(
            event.model_dump(by_alias=True)["messages"]
            for event in reversed(first_events)
            if getattr(event, "type", None) == "MESSAGES_SNAPSHOT"
        )
        second_events = [
            event
            async for event in runner.run({
                "thread_id": thread_id,
                "__ag_ui_snapshot_scope": "test",
                "messages": [*first_snapshot, {"role": "user", "content": "second"}],
            })
        ]
    finally:
        await responses_client.close()

    assert all("conversation" not in payload for payload in transport.payloads)
    assert all("previous_response_id" not in payload for payload in transport.payloads)
    assert [item["role"] for item in transport.payloads[1]["input"]] == ["user", "assistant", "user"]
    assert not [event for event in second_events if getattr(event, "type", None) == "RUN_ERROR"]
    stored = await store.get(scope="test", thread_id=thread_id)
    assert stored is not None
    assert stored.session_state is None


def _sse_event_types(events: list[dict[str, Any]]) -> list[str]:
    """Extract event type strings from parsed SSE events."""
    return [e["event"] for e in events]


# endregion


# region Serialization Helpers


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("metadata", [None, {}, {"foo": "bar", "view": "concise"}])
async def test_request_metadata_is_returned_and_stored(stream: bool, metadata: dict[str, str] | None) -> None:
    agent = _make_agent(
        response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Hello!")])])
    )
    server = _make_server(agent)
    payload: dict[str, Any] = {"input": "Hi", "model": "test-model", "stream": stream, "store": True}
    if metadata is not None:
        payload["metadata"] = metadata

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as http:
        response = await http.post("/responses", json=payload)
        assert response.status_code == 200
        if stream:
            responses = [
                event["data"]["response"]
                for event in _parse_sse_events(response.text)
                if event["event"] in {"response.created", "response.in_progress", "response.completed"}
            ]
            assert len(responses) == 3
            assert [item.get("metadata") for item in responses] == [metadata] * 3
            completed = responses[-1]
        else:
            completed = response.json()
            assert completed.get("metadata") == metadata
        assert completed["status"] == "completed"

        stored = await http.get(f"/responses/{completed['id']}")
        assert stored.status_code == 200
        assert stored.json()["id"] == completed["id"]
        assert stored.json().get("metadata") == metadata


@pytest.mark.parametrize("has_persisted_response", [False, True])
async def test_recovery_preserves_persisted_metadata_or_seeds_request(has_persisted_response: bool) -> None:
    response_id = "resp_metadata_recovery"
    # The SDK's Metadata TypedDict does not declare its supported arbitrary string keys.
    request = CreateResponse(input="Hi", metadata=cast(Metadata, {"source": "request"}))
    context = ResponseContext(response_id=response_id, mode_flags=MagicMock())
    context.is_recovery = True
    if has_persisted_response:
        persisted = ResponseEventStream(
            request=CreateResponse(input="Hi", metadata=cast(Metadata, {"source": "persisted"})),
            response_id=response_id,
        )
        context.persisted_response = cast(ResponseObject, persisted.response)
    created = _create_response_event_stream(context, request).emit_created()

    assert created["type"] == "response.created"
    assert created["response"]["id"] == response_id
    expected = {"source": "persisted" if has_persisted_response else "request"}
    assert created["response"]["metadata"] == expected


def _public_metadata(count: int) -> dict[str, str]:
    return {f"k{index}": f"v{index}" for index in range(count)}


def test_fresh_request_strips_forged_internal_metadata() -> None:
    """A client metadata bag must not seed server-owned recovery state."""
    forged = json.dumps({
        _INCOMPLETE_REASON_KEY: "content_filter",
        _LATEST_CHECKPOINT_ID_KEY: "ckpt_forged",
        "_foundry_provider_output_count": 4,
    })
    request_metadata = {"source": "client", "_internal_metadata": forged}
    request = cast(
        CreateResponse,
        {"input": "Hi", "metadata": request_metadata, "internal_metadata": {_INCOMPLETE_REASON_KEY: "content_filter"}},
    )
    context = ResponseContext(response_id="resp_forged", mode_flags=MagicMock())
    stream = _create_response_event_stream(context, request)

    assert request_metadata["_internal_metadata"] == forged
    assert stream.response.get("metadata") == {"source": "client"}
    assert dict(stream.internal_metadata) == {}
    assert _OutputItemTracker(stream).incomplete_reason is None


def test_fresh_request_with_only_reserved_metadata_keeps_public_metadata_empty() -> None:
    request = CreateResponse(
        input="Hi",
        metadata=cast(Metadata, {"_internal_metadata": json.dumps({_INCOMPLETE_REASON_KEY: "length"})}),
    )
    context = ResponseContext(response_id="resp_reserved_only", mode_flags=MagicMock())
    stream = _create_response_event_stream(context, request)

    assert stream.response.get("metadata") is None
    assert _OutputItemTracker(stream).incomplete_reason is None


@pytest.mark.parametrize("private_envelope", [False, True])
def test_recovery_keeps_trusted_internal_metadata_when_the_request_forges_it(private_envelope: bool) -> None:
    response_id = "resp_trusted_internal"
    forged_request = CreateResponse(
        input="Hi",
        metadata=cast(Metadata, {"_internal_metadata": json.dumps({_INCOMPLETE_REASON_KEY: "max_output_tokens"})}),
    )
    persisted = ResponseEventStream(response_id=response_id)
    persisted.internal_metadata[_INCOMPLETE_REASON_KEY] = "content_filter"
    persisted.internal_metadata[_LATEST_CHECKPOINT_ID_KEY] = "ckpt_real"
    if private_envelope:
        persisted.response["internal_metadata"] = {
            _INCOMPLETE_REASON_KEY: "max_output_tokens",
            _LATEST_CHECKPOINT_ID_KEY: "ckpt_new",
        }
    context = ResponseContext(response_id=response_id, mode_flags=MagicMock())
    context.is_recovery = True
    context.persisted_response = cast(ResponseObject, persisted.response)

    restored = _create_response_event_stream(context, forged_request)

    assert restored.internal_metadata[_INCOMPLETE_REASON_KEY] == "content_filter"
    assert restored.internal_metadata[_LATEST_CHECKPOINT_ID_KEY] == "ckpt_real"
    assert _OutputItemTracker(restored).incomplete_reason == (
        ResponseIncompleteReason.MAX_OUTPUT_TOKENS if private_envelope else ResponseIncompleteReason.CONTENT_FILTER
    )
    assert _hosted_internal_metadata(restored)[_LATEST_CHECKPOINT_ID_KEY] == (
        "ckpt_new" if private_envelope else "ckpt_real"
    )


@pytest.mark.parametrize("invalid", [[], "corrupt", 1])
def test_corrupt_private_checkpoint_metadata_is_rejected(invalid: Any) -> None:
    stream = ResponseEventStream(response_id="resp_corrupt_private")
    stream.response["internal_metadata"] = invalid

    with pytest.raises(RuntimeError, match="persisted host metadata is invalid"):
        _OutputItemTracker(stream)


def test_recovery_without_a_snapshot_still_strips_forged_internal_metadata() -> None:
    request = CreateResponse(
        input="Hi",
        metadata=cast(Metadata, {"source": "client", "_internal_metadata": '{"_incomplete_reason":"content_filter"}'}),
    )
    context = ResponseContext(response_id="resp_recovery_unseeded", mode_flags=MagicMock())
    context.is_recovery = True
    context.persisted_response = None

    stream = _create_response_event_stream(context, request)

    assert stream.response.get("metadata") == {"source": "client"}
    assert _OutputItemTracker(stream).incomplete_reason is None


def test_reserved_metadata_key_does_not_consume_the_host_incomplete_reason_slot() -> None:
    """Fifteen public entries plus a forged reserved key still leave room for the host reason."""
    metadata = _public_metadata(15)
    metadata["_internal_metadata"] = json.dumps({_INCOMPLETE_REASON_KEY: "max_output_tokens"})
    request = CreateResponse(input="Hi", metadata=cast(Metadata, metadata))
    context = ResponseContext(response_id="resp_freed_slot", mode_flags=MagicMock())
    stream = _create_response_event_stream(context, request)
    tracker = _OutputItemTracker(stream)

    tracker.record_finish_reason("content_filter")

    assert tracker.incomplete_reason == ResponseIncompleteReason.CONTENT_FILTER
    stored = stream.response["internal_metadata"]
    assert stored[_INCOMPLETE_REASON_KEY] == "content_filter"
    assert all(stream.response["metadata"][key] == value for key, value in _public_metadata(15).items())


def test_full_public_metadata_records_incomplete_reason_outside_the_quota() -> None:
    metadata = _public_metadata(16)
    request = CreateResponse(input="Hi", metadata=cast(Metadata, metadata))
    context = ResponseContext(response_id="resp_full_metadata", mode_flags=MagicMock())
    stream = _create_response_event_stream(context, request)
    tracker = _OutputItemTracker(stream)

    tracker.record_finish_reason("length")
    tracker.record_finish_reason("content_filter")
    _hosted_internal_metadata(stream)[_LATEST_CHECKPOINT_ID_KEY] = "ckpt_saved"

    assert tracker.incomplete_reason == ResponseIncompleteReason.CONTENT_FILTER
    assert stream.response["metadata"] == metadata
    assert "_internal_metadata" not in stream.response["metadata"]
    assert stream.response["internal_metadata"][_LATEST_CHECKPOINT_ID_KEY] == "ckpt_saved"
    assert stream.response["internal_metadata"][_INCOMPLETE_REASON_KEY] == "content_filter"

    recovered = _OutputItemTracker(
        ResponseEventStream(response=cast(ResponseObject, stream.response), response_id="resp_full_metadata")
    )
    assert recovered.incomplete_reason == ResponseIncompleteReason.CONTENT_FILTER
    recovered.record_finish_reason("stop")
    assert recovered.incomplete_reason == ResponseIncompleteReason.CONTENT_FILTER


class TestSerializationHelpers:
    def test_json_safe_to_str_preserves_structured_conversion_and_falls_back_to_string(self) -> None:
        @dataclass
        class DataclassValue:
            count: int

        class ToDictValue:
            def to_dict(self) -> dict[str, bool]:
                return {"ok": False}

        class SerializationErrorValue:
            def to_dict(self) -> dict[str, Any]:
                raise ValueError("unsupported structure")

            def __str__(self) -> str:
                return "serialization-error"

        class UnexpectedErrorValue:
            def to_dict(self) -> dict[str, Any]:
                raise RuntimeError("unexpected conversion failure")

        cyclic: list[Any] = []
        cyclic.append(cyclic)

        assert json.loads(_json_safe_to_str(DataclassValue(count=0))) == {"count": 0}
        assert json.loads(_json_safe_to_str(ToDictValue())) == {"ok": False}
        assert json.loads(_json_safe_to_str(Path("result.txt"))) == "result.txt"
        for value in (cyclic, {("kind",): "value"}, SerializationErrorValue()):
            assert json.loads(_json_safe_to_str(value)) == str(value)
        with pytest.raises(RuntimeError, match="unexpected conversion failure"):
            _json_safe_to_str(UnexpectedErrorValue())

    def test_stringify_mcp_output_extracts_only_text_content_mappings(self) -> None:
        assert _stringify_mcp_output({"text": "ok"}) == "ok"
        assert _stringify_mcp_output({"type": "text", "text": "ok", "annotations": {"priority": 0}}) == "ok"
        assert json.loads(_stringify_mcp_output({"text": "ok", "count": 0})) == {"text": "ok", "count": 0}
        assert _stringify_mcp_output([{"type": "text", "text": "first"}, {"text": "second"}]) == "firstsecond"


# endregion


# region Initialization


class TestResponsesHostServerInit:
    @pytest.mark.parametrize("agent", [None, 42])
    def test_init_rejects_invalid_agent_source(self, agent: Any) -> None:
        with pytest.raises(TypeError, match="agent must be an agent instance or a zero-argument callable"):
            ResponsesHostServer(agent)

    async def test_zero_argument_agent_class_is_resolved_as_factory(self) -> None:
        server = _make_server(cast(Any, _StrictCustomAgent), history_source="agent")

        response = await _post(server)

        assert response.json()["status"] == "completed"

    def test_init_basic(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        server = _make_server(agent)
        assert server is not None
        assert len(agent.context_providers) == 1
        history_sentinel = agent.context_providers[0]
        assert isinstance(history_sentinel, InMemoryHistoryProvider)
        assert history_sentinel.load_messages is True
        assert history_sentinel.store_inputs is True
        assert history_sentinel.store_outputs is True

    def test_init_uses_default_store_providers(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        server = ResponsesHostServer(agent, response_store=InMemoryResponseProvider())

        assert isinstance(
            server._session_storage_provider,  # pyright: ignore[reportPrivateUsage]
            AgentSessionStoreProvider,
        )
        assert isinstance(
            server._checkpoint_storage_provider,  # pyright: ignore[reportPrivateUsage]
            CheckpointStoreProvider,
        )
        assert isinstance(
            server._function_approval_storage_provider,  # pyright: ignore[reportPrivateUsage]
            FunctionApprovalStoreProvider,
        )

    def test_init_rejects_history_provider_with_load_messages(self) -> None:

        class _LoadMessagesHistoryProvider(HistoryProvider):
            async def get_messages(
                self, session_id: str | None, *, state: dict[str, Any] | None = None, **kwargs: Any
            ) -> list[Message]:
                del session_id, state, kwargs
                return []

            async def save_messages(
                self,
                session_id: str | None,
                messages: Sequence[Message],
                *,
                state: dict[str, Any] | None = None,
                **kwargs: Any,
            ) -> None:
                del session_id, messages, state, kwargs

        hp = _LoadMessagesHistoryProvider(source_id="test", load_messages=True)
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        agent.context_providers = [hp]
        with pytest.raises(RuntimeError, match="HistoryProvider"):
            ResponsesHostServer(agent)

    def test_init_allows_history_provider_with_load_messages_for_agent_history(self) -> None:
        hp = InMemoryHistoryProvider()
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        agent.context_providers = [hp]

        ResponsesHostServer(agent, history_source="agent")

        assert agent.context_providers == [hp]

    def test_init_rejects_invalid_history_source(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )

        with pytest.raises(ValueError, match="history_source"):
            ResponsesHostServer(agent, history_source=cast(Any, "invalid"))

    @pytest.mark.parametrize("option_name", ["conversation_id", "previous_response_id", "conversation"])
    def test_init_rejects_default_service_continuation_for_agent_server_history(self, option_name: str) -> None:
        agent = Agent(
            client=_ServiceStorageRecordingClient(),
            default_options=cast(Any, {option_name: "service-thread"}),
        )

        with pytest.raises(RuntimeError, match=option_name):
            ResponsesHostServer(agent)

    def test_init_allows_default_conversation_id_for_agent_history(self) -> None:
        agent = Agent[ChatOptions](
            client=_ServiceStorageRecordingClient(),
            default_options={"conversation_id": "service-thread"},
        )

        ResponsesHostServer(agent, history_source="agent")

    def test_init_rejects_custom_agent_for_agent_server_history(self) -> None:
        with pytest.raises(RuntimeError, match="history_source='agent'"):
            ResponsesHostServer(cast(Any, _StrictCustomAgent()))

    def test_init_requires_storage_capability_for_agent_server_history(self) -> None:
        agent = _make_agent()
        agent.client = object()

        with pytest.raises(RuntimeError, match="STORES_BY_DEFAULT"):
            ResponsesHostServer(agent)

    def test_failed_init_does_not_mutate_agent(self) -> None:
        agent = Agent[ChatOptions](
            client=_RecordingHistoryClient(),
            default_options={"store": True},
        )

        with pytest.raises(RuntimeError, match="resilient_background"):
            ResponsesHostServer(
                agent,
                options=ResponsesServerOptions(resilient_background=True),
            )

        assert agent.default_options["store"] is True
        assert agent.context_providers == []

    def test_init_rejects_resilient_background_for_non_workflow_agent(self, tmp_path: Path) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        with pytest.raises(RuntimeError, match="resilient_background"):
            ResponsesHostServer(
                agent,
                store=FileResponseStore(storage_dir=tmp_path),
                options=ResponsesServerOptions(resilient_background=True),
            )

    def test_init_rejects_steerable_conversations_for_workflow_agent(self) -> None:
        workflow_agent = _build_text_workflow_agent("hello from workflow")
        with pytest.raises(RuntimeError, match="steerable_conversations=True is temporarily unavailable"):
            ResponsesHostServer(
                cast(SupportsAgentRun, workflow_agent),
                store=InMemoryResponseProvider(),
                options=ResponsesServerOptions(steerable_conversations=True),
            )

    def test_steering_rejected_before_enabling_task_manager_or_starting_host(self) -> None:
        agent_factory = MagicMock()

        def construct(_turn: int) -> str:
            with pytest.raises(RuntimeError, match="steerable_conversations=True is temporarily unavailable") as error:
                ResponsesHostServer(
                    agent=agent_factory,
                    options=ResponsesServerOptions(steerable_conversations=True),
                )
            return str(error.value)

        with (
            patch("azure.ai.agentserver.core.tasks.set_resilient_tasks_enabled") as enable,
            patch("agent_framework_foundry_hosting._responses.ResponsesAgentServerHost.__init__") as base_init,
            ThreadPoolExecutor(max_workers=12) as executor,
        ):
            failures = list(executor.map(construct, range(24)))

        assert len(failures) == 24
        assert all("Azure/azure-sdk-for-python#49233" in failure for failure in failures)
        enable.assert_not_called()
        base_init.assert_not_called()
        agent_factory.assert_not_called()

    async def test_non_steerable_background_still_uses_outer_response_id(self) -> None:
        agent = _make_agent(
            stream_updates=[AgentResponseUpdate(contents=[Content.from_text("finished")], role="assistant")]
        )
        server = _make_server(agent, options=ResponsesServerOptions(steerable_conversations=False))

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as http:
            pending = await http.post("/responses", json={"input": "hello", "store": True, "background": True})
            assert pending.status_code == 200
            response_id = pending.json()["id"]
            for _ in range(100):
                final = await http.get(f"/responses/{response_id}")
                if final.json()["status"] == "completed":
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail(f"Non-steerable background response {response_id} did not finish.")

        assert final.json()["id"] == response_id
        assert "finished" in str(final.json()["output"])

    def test_provider_background_rejects_steering_and_wrong_history_source(self) -> None:
        agent = Agent(client=_ServiceStorageRecordingClient())
        with pytest.raises(ValueError, match="history_source='service'"):
            _make_server(agent, background_source="provider")
        with pytest.raises(RuntimeError, match="temporarily unavailable"):
            _make_server(
                agent,
                history_source="service",
                background_source="provider",
                options=ResponsesServerOptions(steerable_conversations=True),
            )

    def test_store_alias_warns_once_without_deprecating_history_source(self) -> None:
        agent = Agent(client=_ServiceStorageRecordingClient(), default_options=OpenAIChatOptions(store=True))
        with pytest.warns(DeprecationWarning) as recorded:
            warnings.warn("unrelated SDK deprecation", DeprecationWarning, stacklevel=2)
            server = ResponsesHostServer(
                agent,
                history_source="agent",
                store=InMemoryResponseProvider(),
            )
        assert server is not None
        messages = [str(warning.message) for warning in recorded]
        assert not any(message.startswith("history_source is deprecated;") for message in messages)
        assert sum(message.startswith("store= is deprecated;") for message in messages) == 1

    def test_history_and_background_sources_reject_invalid_values(self) -> None:
        agent = _make_agent()
        with pytest.raises(ValueError, match="history_source"):
            _make_server(agent, history_source="host")
        with pytest.raises(ValueError, match="background_source"):
            _make_server(agent, background_source="host")
        with pytest.raises(ValueError, match="unsupported_options"):
            _make_server(agent, unsupported_options="silent")

    @pytest.mark.parametrize(
        "identity_field", ["session_id", "agent_session_id", "user_id", "call_id", "service_session_id"]
    )
    @pytest.mark.parametrize("history_source", ["agent_server", "agent", "service"])
    def test_agent_defaults_cannot_supply_platform_identity(self, identity_field: str, history_source: str) -> None:
        agent = Agent(
            client=_ServiceStorageRecordingClient(),
            default_options=cast(Any, {identity_field: "forged"}),
        )

        with pytest.raises(RuntimeError, match="Model defaults cannot supply Foundry platform identity"):
            _make_server(agent, history_source=history_source)

    async def test_previous_response_requires_existing_agent_session(self) -> None:
        agent = _make_agent()
        server = _make_server(agent, session_store=SessionStore())
        request = CreateResponse(model="m", input="hi", previous_response_id="response-missing")
        context = ResponseContext(response_id="response-current", mode_flags=MagicMock())

        handler = server._handle_response(request, context, asyncio.Event())  # pyright: ignore[reportPrivateUsage]
        events = [event async for event in handler]

        failed_events = [
            event for event in events if isinstance(event, Mapping) and event.get("type") == "response.failed"
        ]
        assert len(failed_events) == 1
        failed_event = cast(Mapping[str, Any], failed_events[0])
        response = cast(Mapping[str, Any], failed_event["response"])
        error = cast(Mapping[str, Any], response["error"])
        assert "Cannot find an existing agent session for previous_response_id=response-missing." in error["message"]
        agent.run.assert_not_called()
        agent.create_session.assert_not_called()


# endregion


# region Session persistence


class TestAgentSessionPersistence:
    @pytest.mark.parametrize(
        ("platform_session_id", "request_session_id", "call_id", "expected_error"),
        [
            ("sandbox-1", "sandbox-1", None, "trusted user ID and call ID"),
            ("", "caller-session", "call-1", "FOUNDRY_AGENT_SESSION_ID"),
            ("sandbox-1", "caller-session", "call-1", "does not match"),
        ],
    )
    async def test_hosted_invalid_identity_fails_without_running_agent(
        self, platform_session_id: str, request_session_id: str, call_id: str | None, expected_error: str
    ) -> None:
        agent = _make_agent()
        server = _make_server(agent, session_store=SessionStore())
        server.config.is_hosted = True
        server.config.session_id = platform_session_id
        request = CreateResponse(model="m", input="hi")
        context = ResponseContext(response_id="response-1", mode_flags=MagicMock())

        with patch(
            "agent_framework_foundry_hosting._responses.get_request_context",
            return_value=FoundryAgentRequestContext(session_id=request_session_id, user_id="user-1", call_id=call_id),
        ):
            events = [
                event
                async for event in server._handle_response(  # pyright: ignore[reportPrivateUsage]
                    request, context, asyncio.Event()
                )
            ]

        types = [event["type"] for event in events if isinstance(event, Mapping)]
        assert types[-1] == "response.failed"
        assert "response.completed" not in types
        failed_events = [
            event for event in events if isinstance(event, Mapping) and event.get("type") == "response.failed"
        ]
        assert len(failed_events) == 1
        failed_event = cast(Mapping[str, Any], failed_events[0])
        response = cast(Mapping[str, Any], failed_event["response"])
        error = cast(Mapping[str, Any], response["error"])
        assert expected_error in error["message"]
        agent.run.assert_not_called()
        agent.create_session.assert_not_called()

    async def test_previous_response_chain_restores_session_state(self) -> None:
        seen_counts: list[int] = []
        seen_session_ids: list[str] = []

        def run_with_state(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del args
            session = kwargs["session"]
            assert isinstance(session, AgentSession)
            count = int(session.state.get("turn_count", 0)) + 1
            session.state["turn_count"] = count
            seen_counts.append(count)
            seen_session_ids.append(session.session_id)

            async def updates() -> AsyncIterator[AgentResponseUpdate]:
                yield AgentResponseUpdate(contents=[Content.from_text(f"turn {count}")], role="assistant")

            return ResponseStream(updates())

        agent = _make_agent()
        agent.run = MagicMock(side_effect=run_with_state)
        server = _make_server(agent)

        first = await _post(server)
        second = await _post(server, previous_response_id=first.json()["id"])
        third = await _post(server, previous_response_id=first.json()["id"])

        assert first.status_code == 200
        assert second.status_code == 200
        assert third.status_code == 200
        assert seen_counts == [1, 2, 2]
        assert seen_session_ids[0] == seen_session_ids[1] == seen_session_ids[2]

        provider = server._session_storage_provider  # pyright: ignore[reportPrivateUsage]
        assert provider is not None

        session_store = provider.get_store(config=server.config, platform_context=get_request_context())
        assert session_store is not None
        first_session = await session_store.get(first.json()["id"])
        second_session = await session_store.get(second.json()["id"])
        third_session = await session_store.get(third.json()["id"])
        assert first_session is not None
        assert second_session is not None
        assert third_session is not None
        assert first_session.state["turn_count"] == 1
        assert second_session.state["turn_count"] == 2
        assert third_session.state["turn_count"] == 2
        assert first_session.session_id == second_session.session_id == third_session.session_id

    async def test_responses_history_is_not_duplicated_by_default_local_history(self) -> None:
        client = _RecordingHistoryClient()
        agent = Agent(client=client, name="History Test Agent")
        store = SessionStore()
        server = _make_server(agent, session_store=store)

        first = await _post(server, input_text="first")
        await _post(server, input_text="second", previous_response_id=first.json()["id"])

        assert [[message.text for message in call] for call in client.calls] == [
            ["first"],
            ["first", "recorded", "second"],
        ]
        assert [provider.source_id for provider in agent.context_providers] == ["_foundry_responses_history"]

        session_id = first.json()["id"]
        stored = await store.get(session_id)
        assert stored is not None
        assert InMemoryHistoryProvider.DEFAULT_SOURCE_ID not in stored.state
        assert "_foundry_responses_history" not in stored.state

    async def test_agent_server_history_disables_service_storage(self) -> None:
        client = _ServiceStorageRecordingClient()
        agent = Agent[ChatOptions](
            client=client,
            name="Service Storage Agent",
            default_options={"store": True},
        )
        store = SessionStore()
        server = _make_server(agent, session_store=store)

        first = await _post(server, input_text="first")
        second = await _post(server, input_text="second", previous_response_id=first.json()["id"])

        assert second.json()["status"] == "completed"
        assert [[message.text for message in call] for call in client.calls] == [
            ["first"],
            ["first", "recorded", "second"],
        ]
        assert client.store_options == [False, False]
        assert client.conversation_ids == [None, None]

        stored = await store.get(second.json()["id"])
        assert stored is not None
        assert stored.service_session_id is None

    async def test_host_history_rejects_storing_default_without_mutating_it(self) -> None:
        client = _RecordingHistoryClient()
        agent = Agent[ChatOptions](
            client=client,
            name="Non-Storing Agent",
            default_options={"store": True},
        )
        with pytest.raises(RuntimeError, match="Remove that developer-owned default"):
            _make_server(agent, session_store=SessionStore())
        assert agent.default_options["store"] is True
        assert agent.context_providers == []

    async def test_host_history_preserves_non_storing_client_default(self) -> None:
        client = _RecordingHistoryClient()
        agent = Agent[ChatOptions](
            client=client,
            default_options={"store": False},
        )
        server = _make_server(agent)
        response = await _post(server)

        assert response.json()["status"] == "completed"
        assert agent.default_options["store"] is False
        assert client.options[0]["store"] is False

    async def test_agent_history_does_not_forward_runtime_options_to_custom_agent(self) -> None:
        agent = _StrictCustomAgent()
        server = _make_server(agent, session_store=SessionStore(), history_source="agent")

        response = await _post(server, input_text="first", temperature=0.5)

        assert response.json()["status"] == "completed"
        assert len(agent.calls) == 1

    async def test_agent_server_history_clears_restored_service_session_id(self) -> None:
        client = _ServiceStorageRecordingClient()
        agent = Agent(client=client, name="Migrated Agent")
        store = SessionStore()
        server = _make_server(agent, session_store=store)
        first = await _post(server, input_text="first")
        first_id = first.json()["id"]
        stale_session = await store.get(first_id)
        assert stale_session is not None
        stale_session.service_session_id = "contaminated-service-thread"
        await store.set(first_id, stale_session)
        client.store_options.clear()
        client.conversation_ids.clear()

        response = await _post(server, input_text="next", previous_response_id=first_id)

        assert response.json()["status"] == "completed"
        assert client.store_options == [False]
        assert client.conversation_ids == [None]
        stored = await store.get(response.json()["id"])
        assert stored is not None
        assert stored.service_session_id is None

    @pytest.mark.parametrize("explicit_store", [True, False], ids=["agent-default", "client-default"])
    async def test_agent_history_preserves_service_storage(self, explicit_store: bool) -> None:
        client = _ServiceStorageRecordingClient()
        agent = Agent(
            client=client,
            name="Agent Managed Service Storage",
            default_options=OpenAIChatOptions(store=True) if explicit_store else None,
        )
        store = SessionStore()
        server = _make_server(agent, session_store=store, history_source="agent")

        first = await _post(server, input_text="first")
        second = await _post(server, input_text="second", previous_response_id=first.json()["id"])

        assert second.json()["status"] == "completed"
        assert [[message.text for message in call] for call in client.calls] == [["first"], ["second"]]
        if explicit_store:
            assert client.store_options == [True, True]
        else:
            assert client.store_options == [None, None]
        assert client.conversation_ids == [None, "service-thread-1"]
        stored = await store.get(second.json()["id"])
        assert stored is not None
        assert stored.service_session_id == "service-thread-1"

    async def test_service_history_preserves_private_continuation(self) -> None:
        client = _ServiceStorageRecordingClient()
        agent = Agent(client=client, default_options=OpenAIChatOptions(store=False))
        store = SessionStore()
        server = _make_server(agent, session_store=store, history_source="service")

        first = await _post(server, input_text="first")
        second = await _post(server, input_text="second", previous_response_id=first.json()["id"])

        assert second.json()["status"] == "completed"
        assert [[message.text for message in call] for call in client.calls] == [["first"], ["second"]]
        assert client.store_options == [True, True]
        assert client.conversation_ids == [None, "service-thread-1"]
        assert "service-thread-1" not in str(second.json())
        assert agent.default_options["store"] is False
        stored = await store.get(second.json()["id"])
        assert stored is not None and stored.service_session_id == "service-thread-1"

    async def test_async_agent_factory_reuses_private_service_session_across_requests(self) -> None:
        clients: list[_ServiceStorageRecordingClient] = []

        async def create_agent() -> SupportsAgentRun:
            client = _ServiceStorageRecordingClient()
            clients.append(client)
            return Agent(client=client, default_options=OpenAIChatOptions(store=True))

        store = SessionStore()
        server = _make_server(create_agent, session_store=store, history_source="service")
        first = await _post(server, input_text="first")
        second = await _post(server, input_text="second", previous_response_id=first.json()["id"])

        assert second.json()["status"] == "completed"
        assert len(clients) == 2
        assert [client.store_options for client in clients] == [[True], [True]]
        assert [client.conversation_ids for client in clients] == [[None], ["service-thread-1"]]
        saved = await store.get(second.json()["id"])
        assert saved is not None and saved.service_session_id == "service-thread-1"

    async def test_service_history_rejects_second_child_of_provider_response(self) -> None:
        client = _ServiceStorageRecordingClient()
        server = _make_server(Agent(client=client), session_store=SessionStore(), history_source="service")
        first = await _post(server, input_text="first")
        second = await _post(server, input_text="second", previous_response_id=first.json()["id"])
        branch = await _post(server, input_text="fork", previous_response_id=first.json()["id"])

        assert second.json()["status"] == "completed"
        assert branch.json()["status"] == "failed"
        assert "cannot be forked" in branch.json()["error"]["message"]
        assert len(client.calls) == 2

    async def test_invalid_approval_does_not_consume_service_parent(self) -> None:
        client = _ServiceStorageRecordingClient()
        store = SessionStore()
        server = _make_server(Agent(client=client), session_store=store, history_source="service")
        first = await _post(server, input_text="first")
        parent_id = first.json()["id"]

        invalid = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {"type": "mcp_approval_response", "approval_request_id": "unknown-approval", "approve": True}
                ],
                "store": True,
                "previous_response_id": parent_id,
            },
        )

        assert invalid.json()["status"] == "failed"
        assert "unknown-approval" in invalid.json()["error"]["message"]
        parent = await store.get(parent_id)
        assert parent is not None and "_foundry_service_child" not in parent.state
        assert len(client.calls) == 1

        retry = await _post(server, input_text="corrected", previous_response_id=parent_id)
        assert retry.json()["status"] == "completed"
        assert [[message.text for message in call] for call in client.calls] == [["first"], ["corrected"]]
        fork = await _post(server, input_text="another child", previous_response_id=parent_id)
        assert fork.json()["status"] == "failed"
        assert "cannot be forked" in fork.json()["error"]["message"]
        assert len(client.calls) == 2

    async def test_agent_history_uses_provider_with_nonstoring_defaults(self) -> None:
        client = _ServiceStorageRecordingClient()
        history = InMemoryHistoryProvider()
        agent = Agent(client=client, context_providers=[history], default_options=OpenAIChatOptions(store=False))
        store = SessionStore()
        server = _make_server(agent, session_store=store, history_source="agent")

        first = await _post(server, input_text="first")
        second = await _post(server, input_text="second", previous_response_id=first.json()["id"])

        assert second.json()["status"] == "completed"
        assert [[message.text for message in call] for call in client.calls] == [
            ["first"],
            ["first", "recorded", "second"],
        ]
        assert client.store_options == [False, False]
        assert agent.default_options["store"] is False
        saved = await store.get(second.json()["id"])
        assert saved is not None and history.source_id in saved.state
        assert saved.service_session_id is None

    @pytest.mark.parametrize("mode", ["agent_server", "service", "agent"])
    async def test_store_false_neither_saves_session_nor_stores_inner_response(self, mode: str) -> None:
        client = _ServiceStorageRecordingClient()
        agent = Agent(client=client, default_options=OpenAIChatOptions(store=True))
        store = SessionStore()
        server = _make_server(agent, session_store=store, history_source=mode)
        approvals = MagicMock(spec=FunctionApprovalStoreProvider)
        server._function_approval_storage_provider = approvals  # pyright: ignore[reportPrivateUsage]

        response = await _post_json(server, {"input": "one shot", "store": False, "model": "test-model"})

        assert response.json()["status"] == "completed", response.json()
        assert await store.get(response.json()["id"]) is None
        assert client.store_options == [False]
        assert client.conversation_ids == [None]
        assert agent.default_options["store"] is True
        provider = cast(MagicMock, server._session_storage_provider)  # pyright: ignore[reportPrivateUsage]
        provider.get_store.assert_not_called()
        approvals.get_store.assert_not_called()

    async def test_store_false_rejects_external_history_and_custom_agent(self) -> None:
        history = _PerServiceCallHistoryProvider()
        agent = Agent(client=_RecordingHistoryClient(), context_providers=[history])
        server = _make_server(agent, history_source="agent")
        response = await _post_json(server, {"input": "one shot", "store": False})
        assert response.json()["status"] == "failed"
        assert "external HistoryProvider" in response.json()["error"]["message"]

        custom = _StrictCustomAgent()
        server = _make_server(custom, history_source="agent")
        response = await _post_json(server, {"input": "one shot", "store": False})
        assert response.json()["status"] == "failed"
        assert "custom agent" in response.json()["error"]["message"]
        assert custom.calls == []

    async def test_store_false_agent_continuation_fails_instead_of_using_service_history(self) -> None:
        client = _ServiceStorageRecordingClient()
        server = _make_server(
            Agent(client=client, default_options=OpenAIChatOptions(store=True)),
            session_store=SessionStore(),
            history_source="agent",
        )
        first = await _post(server)
        request = CreateResponse(input="cannot resume", store=False, previous_response_id=first.json()["id"])
        context = ResponseContext(response_id="one-shot", mode_flags=MagicMock())
        events = [event async for event in server._handle_response(request, context, asyncio.Event())]

        assert "store=false cannot continue agent-managed downstream service history" in _failure_message(events)
        assert len(client.calls) == 1

    async def test_extra_options_overlay_then_developer_hook_preserves_defaults(self) -> None:
        client = _RecordingHistoryClient()
        agent = Agent(client=client, default_options=OpenAIChatOptions(temperature=0.2, max_tokens=256))
        defaults = dict(agent.default_options)

        def prepare_options(_request: Any, options: dict[str, Any]) -> dict[str, Any]:
            options.pop("temperature")
            return options

        server = _make_server(agent, prepare_options=prepare_options)
        response = await _post_json(
            server,
            {
                "input": "hello",
                "model": "test-model",
                "temperature": 0.8,
                "max_output_tokens": 300,
                "max_tokens": 150,
                "session_id": "forged-sandbox",
                "call_id": "forged-call",
            },
        )

        assert response.json()["status"] == "completed"
        assert client.options[0]["temperature"] == 0.2
        assert client.options[0]["max_tokens"] == 150
        assert "session_id" not in client.options[0]
        assert "call_id" not in client.options[0]
        assert agent.default_options == defaults

    async def test_hook_cannot_reintroduce_host_owned_storage_or_identity(self) -> None:
        agent = _make_agent()
        server = _make_server(
            agent,
            prepare_options=lambda _request, options: {**options, "store": True, "agent_session_id": "forged"},
        )
        response = await _post_json(server, {"input": "one shot", "store": False})

        assert response.json()["status"] == "failed"
        assert "host-controlled" in response.json()["error"]["message"]
        agent.run.assert_not_called()

    async def test_prepare_options_failure_is_sanitized(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        private_error_detail = "prepare-options-secret at C:\\sensitive\\prepare_options.py"

        def prepare_options(_request: Any, _options: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError(private_error_detail)

        agent = _make_agent()
        server = _make_server(agent, prepare_options=prepare_options)

        with caplog.at_level(logging.ERROR, logger="agent_framework_foundry_hosting._responses"):
            response = await _post_json(server, {"input": "one shot", "store": False})

        body = response.json()
        assert body["status"] == "failed"
        assert body["error"]["message"] == "An internal server error occurred."
        assert private_error_detail not in response.text
        assert private_error_detail not in caplog.text
        assert "phase=request preparation" in caplog.text
        assert f"response_id={body['id']}" in caplog.text
        assert "error_type=RuntimeError" in caplog.text
        agent.run.assert_not_called()

    async def test_nested_extra_body_cannot_override_unstored_openai_request(self) -> None:
        outbound: list[dict[str, Any]] = []

        def handle_request(request: Any) -> Any:
            outbound.append(json.loads(request.content))
            response = {
                "id": "resp_inner",
                "object": "response",
                "created_at": 0,
                "model": "test-model",
                "status": "completed",
                "output": [],
            }
            event = {"type": "response.completed", "sequence_number": 1, "response": response}
            return _OPENAI_HTTPX.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f"event: response.completed\ndata: {json.dumps(event)}\n\n",
            )

        async with AsyncOpenAI(
            api_key="test-key",
            base_url="https://example.test/v1",
            http_client=DefaultAsyncHttpxClient(transport=_OPENAI_HTTPX.MockTransport(handle_request)),
            max_retries=0,
        ) as openai:
            agent = Agent(client=OpenAIChatClient(model="test-model", async_client=openai))
            server = _make_server(agent)
            rejected = await _post_json(
                server,
                {"input": "unsafe", "store": False, "extra_body": {"extra_body": {"store": True}}},
            )
            assert rejected.json()["status"] == "failed"
            assert "Nested extra_body" in rejected.json()["error"]["message"]
            assert outbound == []

            legacy_default = Agent(
                client=OpenAIChatClient(model="test-model", async_client=openai),
                default_options=cast(Any, {"extra_body": {"store": True}}),
            )
            legacy_server = _make_server(legacy_default, history_source="agent")
            rejected_default = await _post_json(legacy_server, {"input": "unsafe", "store": False})
            assert rejected_default.json()["status"] == "failed"
            assert "default extra_body" in rejected_default.json()["error"]["message"]
            assert outbound == []

            unstored = await _post_json(
                server,
                {"input": "safe", "store": False, "extra_body": {"temperature": 0.1}},
            )

        assert unstored.json()["status"] == "completed", unstored.json()
        assert len(outbound) == 1
        assert outbound[0]["store"] is False
        assert outbound[0]["temperature"] == 0.1
        assert "extra_body" not in outbound[0]

    async def test_unsupported_options_policy_rejects_custom_agent(self) -> None:
        agent = _StrictCustomAgent()
        server = _make_server(agent, history_source="agent", unsupported_options="error")
        response = await _post_json(server, {"input": "hello", "temperature": 0.8})

        assert response.json()["status"] == "failed"
        assert "does not accept caller runtime options" in response.json()["error"]["message"]
        assert agent.calls == []

    @pytest.mark.parametrize(("policy", "warn"), [("warn", True), ("ignore", False)])
    async def test_custom_agent_unsupported_options_warning_policy(
        self, policy: str, warn: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        agent = _StrictCustomAgent()
        server = _make_server(agent, history_source="agent", unsupported_options=policy)

        with caplog.at_level(logging.WARNING):
            response = await _post(server, temperature=0.5)

        assert response.json()["status"] == "completed"
        assert ("Agent doesn't support runtime options" in caplog.text) is warn

    @pytest.mark.parametrize(
        ("finish_reason", "expected_status"),
        [(None, "failed"), ("stop", "completed"), ("length", "incomplete")],
    )
    async def test_streaming_continuation_requires_an_unfinished_final_response(
        self, finish_reason: str | None, expected_status: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agent = Agent(client=_ServiceStorageRecordingClient())

        async def stream_updates() -> AsyncIterator[AgentResponseUpdate]:
            yield AgentResponseUpdate(continuation_token=OpenAIContinuationToken(response_id="private-provider-token"))
            if finish_reason is not None:
                yield AgentResponseUpdate(
                    contents=[Content.from_text("finished")],
                    role="assistant",
                    finish_reason=cast(FinishReasonLiteral, finish_reason),
                    continuation_token=(
                        OpenAIContinuationToken(response_id="private-provider-token")
                        if finish_reason == "length"
                        else None
                    ),
                )

        monkeypatch.setattr(
            agent,
            "run",
            MagicMock(
                side_effect=lambda **_kwargs: ResponseStream(stream_updates(), finalizer=AgentResponse.from_updates)
            ),
        )
        server = _make_server(agent)
        response = await _post_json(server, {"input": "hello", "store": True})

        assert response.json()["status"] == expected_status, response.json()
        assert "private-provider-token" not in str(response.json())

    @pytest.mark.parametrize(
        ("finish_reason", "incomplete_reason"),
        [
            ("stop", None),
            ("tool_calls", None),
            ("length", ResponseIncompleteReason.MAX_OUTPUT_TOKENS),
            ("content_filter", ResponseIncompleteReason.CONTENT_FILTER),
            ("provider_specific", None),
        ],
    )
    def test_provider_background_forwards_finish_reason_without_extra_update(
        self, finish_reason: str, incomplete_reason: ResponseIncompleteReason | None
    ) -> None:
        response = AgentResponse(
            messages=[Message(role="assistant", contents=[Content.from_text("finished")])],
            finish_reason=FinishReason(finish_reason),
            continuation_token=OpenAIContinuationToken(response_id="private-provider-token"),
        )
        updates = _agent_response_updates(response, "outer-response")

        assert len(updates) == 1
        assert updates[0].finish_reason == finish_reason
        assert updates[0].response_id == "outer-response"
        assert updates[0].continuation_token is None
        tracker = _OutputItemTracker(ResponseEventStream(response_id="outer-response"))
        tracker.record_finish_reason(updates[0].finish_reason)
        assert tracker.incomplete_reason == incomplete_reason

    def test_provider_background_forwards_finish_reason_without_output(self) -> None:
        response = AgentResponse(messages=[], finish_reason="content_filter")
        updates = _agent_response_updates(response, "outer-response")

        assert len(updates) == 1
        assert updates[0].contents == []
        assert updates[0].finish_reason == "content_filter"

    @pytest.mark.parametrize("annotate_prefix", [False, True])
    async def test_provider_background_preserves_completed_text_part_citation_offsets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, annotate_prefix: bool
    ) -> None:
        response = AgentResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[
                        Content.from_text(
                            "See ", annotations=[_url_citation(end_index=3)] if annotate_prefix else None
                        ),
                        Content.from_text("Python", annotations=[_url_citation()]),
                    ],
                )
            ],
            finish_reason="stop",
        )
        original_response = copy.deepcopy(response.to_dict())
        agent = Agent(client=_ServiceStorageRecordingClient())

        async def run(messages: Any = None, *, session: AgentSession, **kwargs: Any) -> AgentResponse:
            del messages, kwargs
            session.service_session_id = "private-service-conversation"
            return response

        monkeypatch.setattr(agent, "run", MagicMock(side_effect=run))
        server = _make_server(
            agent,
            session_store=SessionStore(),
            history_source="service",
            background_source="provider",
            options=ResponsesServerOptions(resilient_background=True),
            response_store=FileResponseStore(storage_dir=tmp_path),
        )
        request = CreateResponse(input="hello", store=True, background=True)
        context = ResponseContext(response_id="outer-response", mode_flags=MagicMock())

        with patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])):
            events = [
                event
                async for event in server._handle_response(request, context, asyncio.Event())
                if isinstance(event, Mapping)
            ]

        completed = next(event["response"] for event in events if event["type"] == "response.completed")
        message = next(item for item in completed["output"] if item["type"] == "message")
        parts = [part for part in message["content"] if part["type"] == "output_text"]
        assert len(parts) == len(message["content"])
        assert [part["text"] for part in parts] == ["See ", "Python"]
        assert parts[0]["annotations"] == ([_expected_url_citation(end_index=3)] if annotate_prefix else [])
        assert parts[1]["annotations"] == [_expected_url_citation()]
        annotation_events = [event for event in events if event["type"] == "response.output_text.annotation.added"]
        assert [event["content_index"] for event in annotation_events] == ([0, 1] if annotate_prefix else [1])
        assert annotation_events[-1]["annotation"] == _expected_url_citation()
        content_done = next(
            event for event in events if event["type"] == "response.content_part.done" and event["content_index"] == 1
        )
        assert content_done["part"] == parts[1]
        output_done = next(event for event in events if event["type"] == "response.output_item.done")
        assert output_done["item"] == message
        assert response.to_dict() == original_response

    async def test_provider_background_keeps_private_token_under_outer_response(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agent = Agent(client=_ServiceStorageRecordingClient(), default_options=OpenAIChatOptions(store=True))
        calls: list[dict[str, Any]] = []

        async def run(
            messages: Any = None,
            *,
            session: AgentSession,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> AgentResponse:
            del messages, kwargs
            calls.append(dict(options))
            if "continuation_token" not in options:
                return AgentResponse(
                    messages=[], continuation_token=OpenAIContinuationToken(response_id="private-provider-token")
                )
            session.service_session_id = "private-service-conversation"
            return AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("finished")])])

        monkeypatch.setattr(agent, "run", MagicMock(side_effect=run))
        store = SessionStore()
        server = _make_server(
            agent,
            session_store=store,
            history_source="service",
            background_source="provider",
            options=ResponsesServerOptions(resilient_background=True),
            response_store=FileResponseStore(storage_dir=tmp_path),
        )
        request = CreateResponse(input="hello", store=True, background=True, temperature=0.35)
        context = ResponseContext(response_id="outer-response", mode_flags=MagicMock())
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch("agent_framework_foundry_hosting._responses.asyncio.sleep", new=AsyncMock()),
        ):
            events = [event async for event in server._handle_response(request, context, asyncio.Event())]

        assert [event.get("type") for event in events if isinstance(event, Mapping)][-1] == "response.completed"
        assert [call.get("background") for call in calls] == [True, True]
        assert [call.get("temperature") for call in calls] == [0.35, 0.35]
        assert calls[1]["continuation_token"] == {"response_id": "private-provider-token"}
        assert "private-provider-token" not in str(events)
        saved = await store.get("outer-response")
        assert saved is not None
        assert saved.service_session_id == "private-service-conversation"
        assert saved.state["_foundry_provider_background"]["completed"] is True
        assert saved.state["_foundry_provider_background"]["continuation_token"] == {
            "response_id": "private-provider-token"
        }

        next_agent = _make_agent(
            stream_updates=[AgentResponseUpdate(contents=[Content.from_text("next")], role="assistant")]
        )
        next_agent.client.STORES_BY_DEFAULT = True
        next_server = _make_server(next_agent, session_store=store, history_source="service")
        next_context = ResponseContext(response_id="outer-next", mode_flags=MagicMock())
        with patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])):
            next_events = [
                event
                async for event in next_server._handle_response(
                    CreateResponse(input="next", store=True, previous_response_id="outer-response"),
                    next_context,
                    asyncio.Event(),
                )
            ]

        assert [event.get("type") for event in next_events if isinstance(event, Mapping)][-1] == "response.completed"
        next_session = await store.get("outer-next")
        assert next_session is not None and "_foundry_provider_background" not in next_session.state
        original_session = await store.get("outer-response")
        assert original_session is not None
        assert original_session.state["_foundry_provider_background"]["completed"] is True

    async def test_provider_background_conversation_head_omits_private_recovery_token(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agent = Agent(client=_ServiceStorageRecordingClient())

        async def run(
            messages: Any = None,
            *,
            session: AgentSession,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> AgentResponse:
            del messages, kwargs
            if "continuation_token" not in options:
                return AgentResponse(
                    messages=[], continuation_token=OpenAIContinuationToken(response_id="private-provider-token")
                )
            session.service_session_id = "private-service-conversation"
            return AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("done")])])

        monkeypatch.setattr(agent, "run", MagicMock(side_effect=run))
        store = SessionStore()
        server = _make_server(
            agent,
            session_store=store,
            history_source="service",
            background_source="provider",
            options=ResponsesServerOptions(resilient_background=True),
            response_store=FileResponseStore(storage_dir=tmp_path),
        )
        context = ResponseContext(
            response_id="outer-response", conversation_id="outer-conversation", mode_flags=MagicMock()
        )
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch("agent_framework_foundry_hosting._responses.asyncio.sleep", new=AsyncMock()),
        ):
            events = [
                event
                async for event in server._handle_response(
                    CreateResponse(input="hello", store=True, background=True),
                    context,
                    asyncio.Event(),
                )
            ]

        assert [event.get("type") for event in events if isinstance(event, Mapping)][-1] == "response.completed"
        snapshot = await store.get("outer-response")
        head = await store.get("outer-conversation")
        assert snapshot is not None and snapshot.state["_foundry_provider_background"]["completed"] is True
        assert head is not None and "_foundry_provider_background" not in head.state

    async def test_provider_recovery_without_saved_token_does_not_restart_job(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agent = Agent(client=_ServiceStorageRecordingClient())
        run = MagicMock()
        monkeypatch.setattr(agent, "run", run)
        server = _make_server(
            agent,
            session_store=SessionStore(),
            history_source="service",
            background_source="provider",
            options=ResponsesServerOptions(resilient_background=True),
            response_store=FileResponseStore(storage_dir=tmp_path),
        )
        request = CreateResponse(input="hello", store=True, background=True)
        context = ResponseContext(response_id="outer-response", mode_flags=MagicMock())
        context.is_recovery = True

        with patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])):
            events = [event async for event in server._handle_response(request, context, asyncio.Event())]

        assert "before its continuation token was stored" in _failure_message(events)
        run.assert_not_called()

    async def test_provider_recovery_polls_saved_token_without_reclaiming_parent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = SessionStore()
        await store.set("previous-outer-response", AgentSession(service_session_id="previous-service-session"))
        calls: list[dict[str, Any]] = []

        async def run(
            messages: Any = None,
            *,
            session: AgentSession,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> AgentResponse:
            del messages, kwargs
            calls.append(dict(options))
            if "continuation_token" not in options:
                return AgentResponse(
                    messages=[], continuation_token=OpenAIContinuationToken(response_id="private-provider-token")
                )
            session.service_session_id = "next-service-session"
            return AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("resumed")])])

        first_agent = Agent(client=_ServiceStorageRecordingClient())
        monkeypatch.setattr(first_agent, "run", MagicMock(side_effect=run))
        first_server = _make_server(
            first_agent,
            session_store=store,
            history_source="service",
            background_source="provider",
            options=ResponsesServerOptions(resilient_background=True),
            response_store=FileResponseStore(storage_dir=tmp_path),
        )
        request = CreateResponse(
            input="long job", store=True, background=True, previous_response_id="previous-outer-response"
        )
        first_context = ResponseContext(response_id="outer-recover", mode_flags=MagicMock())
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch(
                "agent_framework_foundry_hosting._responses.asyncio.sleep",
                new=AsyncMock(side_effect=ResponseExitForRecovery()),
            ),
            pytest.raises(ResponseExitForRecovery),
        ):
            _ = [event async for event in first_server._handle_response(request, first_context, asyncio.Event())]

        parent = await store.get("previous-outer-response")
        assert parent is not None and parent.state["_foundry_service_child"] == "outer-recover"
        token_session = await store.get("outer-recover")
        assert token_session is not None
        assert token_session.state["_foundry_provider_background"]["continuation_token"] == {
            "response_id": "private-provider-token"
        }

        resumed_agent = Agent(client=_ServiceStorageRecordingClient())
        monkeypatch.setattr(resumed_agent, "run", MagicMock(side_effect=run))
        resumed_server = _make_server(
            resumed_agent,
            session_store=store,
            history_source="service",
            background_source="provider",
            options=ResponsesServerOptions(resilient_background=True),
            response_store=FileResponseStore(storage_dir=tmp_path),
        )
        recovered_context = ResponseContext(response_id="outer-recover", mode_flags=MagicMock())
        recovered_context.is_recovery = True
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch("agent_framework_foundry_hosting._responses.asyncio.sleep", new=AsyncMock()),
        ):
            events = [
                event async for event in resumed_server._handle_response(request, recovered_context, asyncio.Event())
            ]

        assert [event.get("type") for event in events if isinstance(event, Mapping)][-1] == "response.completed"
        assert [call.get("background") for call in calls] == [True, True]
        saved = await store.get("outer-recover")
        assert saved is not None and saved.service_session_id == "next-service-session"
        assert saved.state["_foundry_provider_background"]["completed"] is True
        assert "private-provider-token" not in str(events)

    @pytest.mark.parametrize("claim_stolen", [False, True])
    async def test_provider_recovery_retains_named_conversation_claim(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, claim_stolen: bool
    ) -> None:
        response_id = f"outer-{uuid.uuid4().hex}"
        conversation_id = f"conversation-{uuid.uuid4().hex}"
        token = OpenAIContinuationToken(response_id="private-provider-token")
        calls: list[dict[str, Any]] = []

        async def run(
            messages: Any = None,
            *,
            session: AgentSession,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> AgentResponse:
            del messages, kwargs
            calls.append(dict(options))
            if "continuation_token" not in options:
                return AgentResponse(messages=[], continuation_token=token)
            session.service_session_id = "private-service-thread"
            return AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("done")])])

        def make_host() -> ResponsesHostServer:
            agent = Agent(client=_ServiceStorageRecordingClient())
            monkeypatch.setattr(agent, "run", MagicMock(side_effect=run))
            return _make_server(
                agent,
                history_source="service",
                background_source="provider",
                options=ResponsesServerOptions(resilient_background=True),
                response_store=FileResponseStore(storage_dir=tmp_path),
            )

        request = CreateResponse(input="hello", store=True, background=True, temperature=0.25)
        initial_context = ResponseContext(
            response_id=response_id, conversation_id=conversation_id, mode_flags=MagicMock()
        )
        initial_host = make_host()
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch(
                "agent_framework_foundry_hosting._responses.asyncio.sleep",
                new=AsyncMock(side_effect=ResponseExitForRecovery()),
            ),
            pytest.raises(ResponseExitForRecovery),
        ):
            _ = [event async for event in initial_host._handle_response(request, initial_context, asyncio.Event())]

        store = AgentSessionStoreProvider().get_store(
            config=initial_host.config, platform_context=get_request_context()
        )
        claimed = await store.get(conversation_id)
        assert claimed is not None and claimed.state["_foundry_conversation_claim"] == response_id
        if claim_stolen:
            claimed.state["_foundry_conversation_claim"] = "another-response"
            await store.set(conversation_id, claimed)

        recovered_context = ResponseContext(
            response_id=response_id, conversation_id=conversation_id, mode_flags=MagicMock()
        )
        recovered_context.is_recovery = True
        recovered_host = make_host()
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch("agent_framework_foundry_hosting._responses.asyncio.sleep", new=AsyncMock()),
        ):
            events = [
                event async for event in recovered_host._handle_response(request, recovered_context, asyncio.Event())
            ]

        head = await store.get(conversation_id)
        assert head is not None
        if claim_stolen:
            assert "claim is no longer held" in _failure_message(events)
            assert head.state["_foundry_conversation_claim"] == "another-response"
            assert len(calls) == 1
        else:
            terminal = events[-1]
            assert isinstance(terminal, Mapping) and terminal["type"] == "response.completed"
            assert [call.get("background") for call in calls] == [True, True]
            assert [call.get("temperature") for call in calls] == [0.25, 0.25]
            assert "_foundry_conversation_claim" not in head.state
            assert head.service_session_id == "private-service-thread"
        assert "private-provider-token" not in str(events)

    @pytest.mark.parametrize("ownership", ["same-response", "other-claim", "other-completion", "claim-during-recovery"])
    async def test_provider_recovery_after_conversation_head_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ownership: str
    ) -> None:
        response_id = f"outer-{uuid.uuid4().hex}"
        conversation_id = f"conversation-{uuid.uuid4().hex}"
        token = OpenAIContinuationToken(response_id="private-provider-token")
        run = AsyncMock()

        async def provider_run(
            messages: Any = None,
            *,
            session: AgentSession,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> AgentResponse:
            del messages, kwargs
            await run(options)
            if "continuation_token" not in options:
                return AgentResponse(messages=[], continuation_token=token)
            session.service_session_id = "private-service-thread"
            return AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("done")])])

        def make_host() -> ResponsesHostServer:
            agent = Agent(client=_ServiceStorageRecordingClient())
            monkeypatch.setattr(agent, "run", MagicMock(side_effect=provider_run))
            return _make_server(
                agent,
                history_source="service",
                background_source="provider",
                options=ResponsesServerOptions(resilient_background=True),
                response_store=FileResponseStore(storage_dir=tmp_path),
            )

        original_set = FoundryAgentSessionStore.set

        async def crash_after_head_write(store: FoundryAgentSessionStore, key: str, session: AgentSession) -> None:
            await original_set(store, key, session)
            if key == conversation_id and session.state.get("_foundry_conversation_committed") == response_id:
                raise ResponseExitForRecovery

        server = make_host()
        context = ResponseContext(response_id=response_id, conversation_id=conversation_id, mode_flags=MagicMock())
        request = CreateResponse(input="hello", store=True, background=True)
        snapshots: list[dict[str, Any]] = []
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(FoundryAgentSessionStore, "set", new=crash_after_head_write),
            patch("agent_framework_foundry_hosting._responses.asyncio.sleep", new=AsyncMock()),
            pytest.raises(ResponseExitForRecovery),
        ):
            async for event in server._handle_response(request, context, asyncio.Event()):
                if isinstance(event, ResponseCheckpointEvent):
                    snapshots.append(copy.deepcopy(dict(event.response)))

        store = AgentSessionStoreProvider().get_store(config=server.config, platform_context=get_request_context())
        head = await store.get(conversation_id)
        saved = await store.get(response_id)
        assert head is not None and "_foundry_conversation_claim" not in head.state
        assert head.state["_foundry_conversation_committed"] == response_id
        assert saved is not None and saved.state["_foundry_provider_background"]["completed"] is True
        assert snapshots and snapshots[-1]["status"] == "in_progress"
        assert run.await_count == 2
        if ownership == "other-claim":
            head.state["_foundry_conversation_claim"] = "newer-response"
            await store.set(conversation_id, head)
        elif ownership == "other-completion":
            head.state["_foundry_conversation_committed"] = "newer-response"
            await store.set(conversation_id, head)

        original_get = FoundryAgentSessionStore.get
        raced = False

        async def claim_after_recovery_read(reader: FoundryAgentSessionStore, key: str) -> AgentSession | None:
            nonlocal raced
            loaded = await original_get(reader, key)
            if key == conversation_id and ownership == "claim-during-recovery" and not raced:
                raced = True
                newer = await original_get(cast(FoundryAgentSessionStore, store), key)
                assert newer is not None
                newer.state["_foundry_conversation_claim"] = "newer-response"
                await store.set(key, newer)
            return loaded

        recovered = ResponseContext(response_id=response_id, conversation_id=conversation_id, mode_flags=MagicMock())
        recovered.is_recovery = True
        recovered.persisted_response = cast(ResponseObject, snapshots[-1])
        recovered_host = make_host()
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(FoundryAgentSessionStore, "get", new=claim_after_recovery_read),
            patch("agent_framework_foundry_hosting._responses.asyncio.sleep", new=AsyncMock()),
        ):
            events = [event async for event in recovered_host._handle_response(request, recovered, asyncio.Event())]

        if ownership in ("other-claim", "other-completion"):
            assert "claim is no longer held" in _failure_message(events)
        else:
            terminal = events[-1]
            assert isinstance(terminal, Mapping) and terminal["type"] == "response.completed"
            assert [item["type"] for item in terminal["response"]["output"]] == ["message"]
            message = terminal["response"]["output"][0]
            assert message["type"] == "message"
            content = message["content"][0]
            assert content["type"] == "output_text"
            assert content["text"] == "done"
        assert run.await_count == 2, "Recovery must not re-poll or submit provider work after this head commit."
        final_head = await store.get(conversation_id)
        assert final_head is not None
        if ownership in ("other-claim", "claim-during-recovery"):
            assert final_head.state["_foundry_conversation_claim"] == "newer-response"
        elif ownership == "other-completion":
            assert final_head.state["_foundry_conversation_committed"] == "newer-response"
        else:
            assert final_head.state["_foundry_conversation_committed"] == response_id
        assert "private-provider-token" not in str(events)

    @pytest.mark.parametrize("recovery_stage", [None, "before-output", "during-output", "after-checkpoint"])
    async def test_provider_background_polls_keep_options_and_new_token_after_tool(
        self, tmp_path: Path, recovery_stage: str | None
    ) -> None:
        executions: list[str] = []

        @tool(approval_mode="never_require")
        def send_email(to: str) -> str:
            executions.append(to)
            return "sent"

        def openai_response(
            response_id: str,
            status: str,
            output: Any | None = None,
            usage: OpenAIResponseUsage | None = None,
        ) -> MagicMock:
            response = MagicMock()
            response.id = response_id
            response.status = status
            response.conversation = None
            response.model = "test-model"
            response.created_at = 1_700_000_000
            response.usage = usage
            response.metadata = {}
            response.incomplete_details = None
            response.output = [] if output is None else [output]
            response.parse = MagicMock(return_value=response)
            response.headers = {}
            return response

        call = MagicMock(
            type="function_call",
            call_id="call_1",
            arguments='{"to": "bob"}',
            id="fc_1",
            status="completed",
        )
        call.name = "send_email"
        message = MagicMock(
            type="message",
            content=[MagicMock(type="output_text", text="Email sent.", annotations=[], logprobs=None)],
        )
        partial_message = MagicMock(
            type="message",
            content=[MagicMock(type="output_text", text="Email", annotations=[], logprobs=None)],
        )
        create = AsyncMock(
            side_effect=[
                openai_response("private-first-token", "in_progress", partial_message),
                openai_response("private-second-token", "in_progress", partial_message),
            ]
        )
        retrieve = AsyncMock(
            side_effect=[
                openai_response("private-first-token", "in_progress"),
                openai_response(
                    "private-first-token",
                    "completed",
                    call,
                    OpenAIResponseUsage.model_validate({
                        "input_tokens": 5,
                        "output_tokens": 2,
                        "total_tokens": 7,
                        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                        "output_tokens_details": {"reasoning_tokens": 0},
                    }),
                ),
                openai_response(
                    "private-second-token",
                    "completed",
                    message,
                    OpenAIResponseUsage.model_validate({
                        "input_tokens": 3,
                        "output_tokens": 4,
                        "total_tokens": 7,
                        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                        "output_tokens_details": {"reasoning_tokens": 0},
                    }),
                ),
            ]
        )
        client = OpenAIChatClient(model="test-model", api_key="test-key")
        client.function_invocation_configuration["max_iterations"] = 4
        agent = Agent(client=client, tools=[send_email])

        class CrashBeforeOutputStore(SessionStore):
            crashed = False

            async def set(self, session_id: str, session: AgentSession) -> None:
                # Exercise the same serialization boundary as durable storage.
                await super().set(session_id, AgentSession.from_dict(session.to_dict()))
                state = session.state.get("_foundry_provider_background", {})
                if recovery_stage == "before-output" and state.get("outputs") and not self.crashed:
                    self.crashed = True
                    raise ResponseExitForRecovery

        store = CrashBeforeOutputStore()
        server = _make_server(
            agent,
            session_store=store,
            history_source="service",
            background_source="provider",
            options=ResponsesServerOptions(resilient_background=True),
            response_store=FileResponseStore(storage_dir=tmp_path),
        )
        context = ResponseContext(response_id="outer-tool-response", mode_flags=MagicMock())
        request = CreateResponse(input="email bob", store=True, background=True, temperature=0.42)
        snapshots: list[dict[str, Any]] = []

        with (
            patch.object(
                ResponseContext,
                "get_input_items",
                new=AsyncMock(return_value=[cast(Item, {"type": "message", "role": "user", "content": "email bob"})]),
            ),
            patch.object(client.client.responses.with_raw_response, "create", new=create),
            patch.object(client.client.responses.with_raw_response, "retrieve", new=retrieve),
            patch("agent_framework_foundry_hosting._responses.asyncio.sleep", new=AsyncMock()),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, asyncio.Event()),
            )
            events: list[Any] = []
            try:
                async for event in handler:
                    if isinstance(event, ResponseCheckpointEvent):
                        snapshots.append(copy.deepcopy(dict(event.response)))
                        if recovery_stage == "after-checkpoint":
                            raise ResponseExitForRecovery
                    elif (
                        recovery_stage == "during-output"
                        and isinstance(event, Mapping)
                        and event.get("type") == "response.function_call_arguments.delta"
                    ):
                        raise ResponseExitForRecovery
                    events.append(event)
            except ResponseExitForRecovery:
                assert recovery_stage is not None
            finally:
                await handler.aclose()
            if recovery_stage is not None:
                recovered = ResponseContext(response_id=context.response_id, mode_flags=MagicMock())
                recovered.is_recovery = True
                if snapshots:
                    recovered.persisted_response = cast(ResponseObject, snapshots[-1])
                events = [event async for event in server._handle_response(request, recovered, asyncio.Event())]

        terminal = events[-1]
        assert isinstance(terminal, Mapping)
        if terminal["type"] == "response.failed":
            pytest.fail(_failure_message(events))
        assert terminal["type"] == "response.completed"
        assert executions == ["bob"]
        output = terminal["response"]["output"]
        assert [item["type"] for item in output] == ["function_call", "function_call_output", "message"]
        assert output[0]["call_id"] == output[1]["call_id"] == "call_1"
        assert output[0]["name"] == "send_email"
        assert json.loads(output[0]["arguments"]) == {"to": "bob"}
        assert output[1]["output"] == "sent"
        assert output[2]["content"][0]["text"] == "Email sent."
        assert terminal["response"]["usage"]["input_tokens"] == 8
        assert terminal["response"]["usage"]["output_tokens"] == 6
        assert terminal["response"]["usage"]["total_tokens"] == 14
        assert create.await_count == 2
        assert retrieve.await_count == 3
        assert [entry.kwargs["background"] for entry in create.await_args_list] == [True, True]
        assert [entry.kwargs["temperature"] for entry in create.await_args_list] == [0.42, 0.42]
        follow_up = create.await_args_list[1].kwargs
        assert follow_up["previous_response_id"] == "private-first-token"
        assert [
            (item["call_id"], item["output"]) for item in follow_up["input"] if item["type"] == "function_call_output"
        ] == [("call_1", "sent")]
        assert [entry.args[0] for entry in retrieve.await_args_list] == [
            "private-first-token",
            "private-first-token",
            "private-second-token",
        ]
        saved = await store.get(context.response_id)
        assert saved is not None
        assert saved.state["_foundry_provider_background"]["continuation_token"] == {
            "response_id": "private-second-token"
        }
        assert saved.state["_foundry_provider_background"]["completed"] is True
        assert "private-first-token" not in str(events)
        assert "private-second-token" not in str(events)

    @pytest.mark.parametrize("stage", ["submit", "sleep", "poll"])
    @pytest.mark.parametrize("interruption", ["cancel", "shutdown"])
    async def test_provider_background_observes_lifecycle_during_blocked_work(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        stage: str,
        interruption: str,
    ) -> None:
        entered = asyncio.Event()
        stopped = asyncio.Event()
        blocked = asyncio.Event()
        agent = Agent(client=_ServiceStorageRecordingClient())
        token = OpenAIContinuationToken(response_id="private-provider-token")
        submissions = 0

        async def run(
            messages: Any = None,
            *,
            session: AgentSession,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> AgentResponse:
            nonlocal submissions
            del messages, session, kwargs
            if "continuation_token" not in options:
                submissions += 1
                if stage == "submit":
                    entered.set()
                    try:
                        await blocked.wait()
                    finally:
                        stopped.set()
                return AgentResponse(messages=[], continuation_token=token)
            if stage == "poll":
                entered.set()
                try:
                    await blocked.wait()
                finally:
                    stopped.set()
            return AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("done")])])

        async def sleep(_seconds: float) -> None:
            if stage == "sleep":
                entered.set()
                try:
                    await blocked.wait()
                finally:
                    stopped.set()

        monkeypatch.setattr(agent, "run", MagicMock(side_effect=run))
        store = SessionStore()
        server = _make_server(
            agent,
            session_store=store,
            history_source="service",
            background_source="provider",
            options=ResponsesServerOptions(resilient_background=True),
            response_store=FileResponseStore(storage_dir=tmp_path),
        )
        response_id = f"outer-{stage}-{interruption}"
        context = ResponseContext(response_id=response_id, mode_flags=MagicMock())
        request = CreateResponse(input="hello", store=True, background=True)
        cancellation_signal = asyncio.Event()
        exit_for_recovery = AsyncMock(side_effect=ResponseExitForRecovery())

        async def collect_events() -> list[Any]:
            return [event async for event in server._handle_response(request, context, cancellation_signal)]

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "exit_for_recovery", new=exit_for_recovery),
            patch("agent_framework_foundry_hosting._responses.asyncio.sleep", new=sleep),
            caplog.at_level(logging.WARNING),
        ):
            task = asyncio.create_task(collect_events())
            try:
                await asyncio.wait_for(entered.wait(), timeout=3)
                if interruption == "cancel":
                    context.client_cancelled = True
                    cancellation_signal.set()
                    events = await asyncio.wait_for(task, timeout=3)
                    assert all(
                        event.get("type") not in ("response.completed", "response.failed")
                        for event in events
                        if isinstance(event, Mapping)
                    ), _failure_message(events)
                    exit_for_recovery.assert_not_awaited()
                else:
                    context.shutdown.set()
                    if stage == "submit":
                        events = await asyncio.wait_for(task, timeout=3)
                        assert "cannot safely retry" in _failure_message(events)
                        exit_for_recovery.assert_not_awaited()
                    else:
                        with pytest.raises(ResponseExitForRecovery):
                            await asyncio.wait_for(task, timeout=3)
                        exit_for_recovery.assert_awaited_once()
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

        assert stopped.is_set()
        assert submissions == 1
        saved = await store.get(response_id)
        if stage == "submit":
            assert saved is None
            if interruption == "cancel":
                assert "remote work may continue" in caplog.text
        else:
            assert saved is not None
            assert saved.state["_foundry_provider_background"]["continuation_token"] == token
            assert saved.state["_foundry_provider_background"].get("completed") is None

    async def test_completed_provider_result_wins_simultaneous_shutdown(self) -> None:
        shutdown = asyncio.Event()

        async def complete_with_token() -> str:
            shutdown.set()
            return "private-token"

        completed, result = await _await_before_signal(complete_with_token, shutdown)
        assert completed is True and result == "private-token"

        operation = MagicMock()
        completed, result = await _await_before_signal(operation, shutdown)
        assert completed is False and result is None
        operation.assert_not_called()

    @pytest.mark.parametrize("metadata_count", [15, 16])
    @pytest.mark.parametrize("crash_stage", ["before-checkpoint", "after-checkpoint"])
    @pytest.mark.parametrize("finish_reason", ["stop", "length", "content_filter"])
    async def test_provider_recovery_keeps_checkpointed_output_once(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        metadata_count: int,
        crash_stage: str,
        finish_reason: FinishReasonLiteral,
    ) -> None:
        response_id = IdGenerator.new_response_id()
        metadata = _public_metadata(metadata_count)
        calls: list[dict[str, Any]] = []

        async def run(
            messages: Any = None,
            *,
            session: AgentSession,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> AgentResponse:
            del messages, kwargs
            calls.append(dict(options))
            if "continuation_token" not in options:
                return AgentResponse(
                    messages=[], continuation_token=OpenAIContinuationToken(response_id="private-cursor-token")
                )
            session.service_session_id = "private-cursor-conversation"
            return AgentResponse(
                messages=[Message(role="assistant", contents=[Content.from_text("done")])],
                usage_details={"input_token_count": 3, "output_token_count": 2, "total_token_count": 5},
                finish_reason=FinishReason(finish_reason),
            )

        def make_host() -> ResponsesHostServer:
            agent = Agent(client=_ServiceStorageRecordingClient())
            monkeypatch.setattr(agent, "run", MagicMock(side_effect=run))
            return _make_server(
                agent,
                history_source="service",
                background_source="provider",
                options=ResponsesServerOptions(resilient_background=True),
                response_store=FileResponseStore(storage_dir=tmp_path),
            )

        request = CreateResponse(input="hello", store=True, background=True, metadata=cast(Metadata, metadata))
        server = make_host()
        context = ResponseContext(response_id=response_id, mode_flags=MagicMock())
        response_store = FileResponseStore(storage_dir=tmp_path)
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch("agent_framework_foundry_hosting._responses.asyncio.sleep", new=AsyncMock()),
        ):
            handler = cast(AsyncGenerator[Any, None], server._handle_response(request, context, asyncio.Event()))
            crashed = False
            try:
                async for event in handler:
                    if isinstance(event, ResponseCheckpointEvent):
                        await response_store.update_response(copy.deepcopy(event.response))
                        if crash_stage == "after-checkpoint":
                            crashed = True
                            break
                    elif isinstance(event, Mapping):
                        if event.get("type") == "response.created":
                            await response_store.create_response(copy.deepcopy(event["response"]), [], [])
                        elif crash_stage == "before-checkpoint" and event.get("type") == "response.output_item.done":
                            crashed = True
                            break
            finally:
                await handler.aclose()
            assert crashed
            checkpoint = await FileResponseStore(storage_dir=tmp_path).get_response(response_id)
            assert checkpoint is not None
            session_store = AgentSessionStoreProvider().get_store(
                config=server.config, platform_context=get_request_context()
            )
            saved = await session_store.get(response_id)
            assert saved is not None
            private_checkpoint = saved.to_dict()

            for _ in range(2):
                # Restart independently from the same paired durable checkpoint.
                restore_store = AgentSessionStoreProvider().get_store(
                    config=server.config, platform_context=get_request_context()
                )
                await restore_store.get(response_id)
                await restore_store.set(response_id, AgentSession.from_dict(copy.deepcopy(private_checkpoint)))
                await FileResponseStore(storage_dir=tmp_path).update_response(copy.deepcopy(checkpoint))
                recovered = ResponseContext(response_id=response_id, mode_flags=MagicMock())
                recovered.is_recovery = True
                recovered.persisted_response = await FileResponseStore(storage_dir=tmp_path).get_response(response_id)
                restarted = make_host()
                events = [event async for event in restarted._handle_response(request, recovered, asyncio.Event())]
                terminal = events[-1]
                assert isinstance(terminal, Mapping)
                if finish_reason == "stop":
                    assert terminal["type"] == "response.completed"
                else:
                    assert terminal["type"] == "response.incomplete"
                response = terminal["response"]
                assert len(response["output"]) == 1
                message = response["output"][0]
                assert message["type"] == "message"
                assert len(message["content"]) == 1
                content = message["content"][0]
                assert content["type"] == "output_text"
                assert content["text"] == "done"
                assert response["usage"]["total_tokens"] == 5
                if finish_reason != "stop":
                    expected_reason = "max_output_tokens" if finish_reason == "length" else "content_filter"
                    assert response["incomplete_details"] == {"reason": expected_reason}
                await response_store.update_response(response)
                fetched = await _get_response(restarted, response_id)
                assert fetched.status_code == 200, fetched.text
                public = fetched.json()
                assert public["metadata"] == metadata
                assert "internal_metadata" not in public
                assert "_internal_metadata" not in public["metadata"]
                assert "private-cursor-token" not in str(public)
                assert len(calls) == 2

    async def test_final_provider_poll_keeps_token_for_crash_recovery(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = SessionStore()
        token = OpenAIContinuationToken(response_id="private-provider-token")
        calls: list[dict[str, Any]] = []

        async def run(
            messages: Any = None,
            *,
            session: AgentSession,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> AgentResponse:
            del messages, kwargs
            calls.append(dict(options))
            if "continuation_token" not in options:
                return AgentResponse(messages=[], continuation_token=token)
            session.service_session_id = "private-conversation"
            return AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("finished")])])

        def make_host() -> ResponsesHostServer:
            agent = Agent(client=_ServiceStorageRecordingClient())
            monkeypatch.setattr(agent, "run", MagicMock(side_effect=run))
            return _make_server(
                agent,
                session_store=store,
                history_source="service",
                background_source="provider",
                options=ResponsesServerOptions(resilient_background=True),
                response_store=FileResponseStore(storage_dir=tmp_path),
            )

        server = make_host()
        request = CreateResponse(input="hello", store=True, background=True)
        context = ResponseContext(response_id="outer-recovered", mode_flags=MagicMock())

        def shutdown_before_output(response: AgentResponse, response_id: str) -> list[AgentResponseUpdate]:
            context.shutdown.set()
            return _agent_response_updates(response, response_id)

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "exit_for_recovery", new=AsyncMock(side_effect=ResponseExitForRecovery())),
            patch("agent_framework_foundry_hosting._responses.asyncio.sleep", new=AsyncMock()),
            patch("agent_framework_foundry_hosting._responses._agent_response_updates", new=shutdown_before_output),
            pytest.raises(ResponseExitForRecovery),
        ):
            _ = [event async for event in server._handle_response(request, context, asyncio.Event())]

        saved = await store.get("outer-recovered")
        assert saved is not None
        state = saved.state["_foundry_provider_background"]
        assert state["outer_response_id"] == "outer-recovered"
        assert state["continuation_token"] == token
        assert state["completed"] is True
        assert len(state["outputs"]) == 1

        recovered = ResponseContext(response_id="outer-recovered", mode_flags=MagicMock())
        recovered.is_recovery = True
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch("agent_framework_foundry_hosting._responses.asyncio.sleep", new=AsyncMock()),
        ):
            events = [event async for event in make_host()._handle_response(request, recovered, asyncio.Event())]

        assert [event.get("type") for event in events if isinstance(event, Mapping)][-1] == "response.completed"
        assert "private-provider-token" not in str(events)
        assert [option.get("background") for option in calls] == [True, True]
        assert all(option["continuation_token"] == token for option in calls[1:])

    @pytest.mark.parametrize("phase", ["submit", "poll", "save"])
    async def test_provider_errors_cannot_reveal_private_token(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, phase: str
    ) -> None:
        agent = Agent(client=_ServiceStorageRecordingClient())

        class FailingTokenStore(SessionStore):
            async def set(self, session_id: str, session: AgentSession) -> None:
                del session_id, session
                raise RuntimeError("storage failed for private-provider-token")

        async def run(
            messages: Any = None,
            *,
            session: AgentSession,
            options: Mapping[str, Any],
            **kwargs: Any,
        ) -> AgentResponse:
            del messages, session, kwargs
            if "continuation_token" not in options:
                if phase == "submit":
                    raise RuntimeError("provider submit failed for private-provider-token")
                return AgentResponse(
                    messages=[], continuation_token=OpenAIContinuationToken(response_id="private-provider-token")
                )
            if phase == "poll":
                raise RuntimeError("provider poll failed for private-provider-token")
            return AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("done")])])

        monkeypatch.setattr(agent, "run", MagicMock(side_effect=run))
        server = _make_server(
            agent,
            session_store=FailingTokenStore() if phase == "save" else SessionStore(),
            history_source="service",
            background_source="provider",
            options=ResponsesServerOptions(resilient_background=True),
            response_store=FileResponseStore(storage_dir=tmp_path),
        )
        request = CreateResponse(input="hello", store=True, background=True)
        context = ResponseContext(response_id="outer-response", mode_flags=MagicMock())
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch("agent_framework_foundry_hosting._responses.asyncio.sleep", new=AsyncMock()),
            caplog.at_level(logging.WARNING),
        ):
            events = [event async for event in server._handle_response(request, context, asyncio.Event())]

        error = _failure_message(events)
        assert "private-provider-token" not in error
        assert "private-provider-token" not in str(events)
        assert "private-provider-token" not in caplog.text
        for record in caplog.records:
            if record.name == "agent_framework_foundry_hosting._responses" and record.exc_info:
                exception = record.exc_info[1]
                assert exception is not None and exception.__cause__ is None and exception.__context__ is None

    async def test_steering_keeps_superseded_snapshot_without_replacing_conversation_head(self) -> None:
        store = SessionStore()
        await store.set("conversation-head", AgentSession())
        first_continues = asyncio.Event()
        calls = 0
        agent = _make_agent()

        def run_with_state(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            nonlocal calls
            del args
            calls += 1
            turn = calls
            kwargs["session"].state["turn"] = turn

            async def updates() -> AsyncIterator[AgentResponseUpdate]:
                yield AgentResponseUpdate(contents=[Content.from_text(f"turn {turn}")], role="assistant")
                if turn == 1:
                    await first_continues.wait()
                    yield AgentResponseUpdate(contents=[Content.from_text("stale")], role="assistant")

            return ResponseStream(updates(), finalizer=AgentResponse.from_updates)

        agent.run = MagicMock(side_effect=run_with_state)
        server = _make_server(agent, session_store=store)
        # Exercise the handler's superseded-turn snapshot invariant without starting SDK steering.
        server._host_options = ResponsesServerOptions(steerable_conversations=True)  # pyright: ignore[reportPrivateUsage]
        first = ResponseContext(
            response_id="first-response", conversation_id="conversation-head", mode_flags=MagicMock()
        )
        second = ResponseContext(
            response_id="second-response", conversation_id="conversation-head", mode_flags=MagicMock()
        )
        first_signal = asyncio.Event()
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
        ):
            first_handler = server._handle_response(CreateResponse(input="first"), first, first_signal)
            async for event in first_handler:
                if isinstance(event, Mapping) and event.get("type") == "response.output_text.delta":
                    break
            newer = [
                event
                async for event in server._handle_response(CreateResponse(input="second"), second, asyncio.Event())
            ]
            first_signal.set()
            older = [event async for event in first_handler]

        assert isinstance(newer[-1], Mapping) and newer[-1]["type"] == "response.completed"
        assert isinstance(older[-1], Mapping) and older[-1]["type"] == "response.completed"
        first_snapshot = await store.get("first-response")
        second_snapshot = await store.get("second-response")
        conversation_head = await store.get("conversation-head")
        assert first_snapshot is not None and first_snapshot.state["turn"] == 1
        assert second_snapshot is not None and second_snapshot.state["turn"] == 2
        assert conversation_head is not None and conversation_head.state["turn"] == 2

    @pytest.mark.parametrize("existing_head", [False, True])
    async def test_service_conversation_claim_prevents_parallel_provider_dispatch(self, existing_head: bool) -> None:
        conversation_id = f"conversation-{uuid.uuid4().hex}"
        both_loaded = asyncio.Event()
        release_provider = asyncio.Event()
        provider_started = asyncio.Event()
        reads = 0
        original_get = FoundryAgentSessionStore.get

        async def concurrent_get(store: FoundryAgentSessionStore, key: str) -> AgentSession | None:
            nonlocal reads
            session = await original_get(store, key)
            if key == conversation_id and reads < 2:
                reads += 1
                if reads == 2:
                    both_loaded.set()
                await asyncio.wait_for(both_loaded.wait(), timeout=10)
            return session

        calls: list[int] = []
        agent = _make_agent()
        agent.client.STORES_BY_DEFAULT = True

        def run(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del args
            turn = len(calls) + 1
            calls.append(turn)
            kwargs["session"].service_session_id = "private-service-thread"

            async def updates() -> AsyncIterator[AgentResponseUpdate]:
                if turn == 1:
                    provider_started.set()
                    await release_provider.wait()
                yield AgentResponseUpdate(contents=[Content.from_text(f"turn {turn}")], role="assistant")

            return ResponseStream(updates(), finalizer=AgentResponse.from_updates)

        agent.run = MagicMock(side_effect=run)
        server = _make_server(agent, history_source="service")
        if existing_head:
            seed_store = server._session_storage_provider.get_store(  # pyright: ignore[reportPrivateUsage]
                config=server.config, platform_context=get_request_context()
            )
            await seed_store.set(conversation_id, AgentSession(service_session_id="private-service-thread"))

        async def collect(response_id: str) -> list[Any]:
            context = ResponseContext(
                response_id=response_id,
                conversation_id=conversation_id,
                mode_flags=MagicMock(),
            )
            return [
                event
                async for event in server._handle_response(
                    CreateResponse(input="hello", store=True), context, asyncio.Event()
                )
            ]

        with (
            patch.object(FoundryAgentSessionStore, "get", new=concurrent_get),
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
        ):
            pending = {asyncio.create_task(collect(f"response-{uuid.uuid4().hex}")) for _ in range(2)}
            try:
                await asyncio.wait_for(provider_started.wait(), timeout=10)
                done, pending = await asyncio.wait(pending, timeout=10, return_when=asyncio.FIRST_COMPLETED)
                assert len(done) == len(pending) == 1
                assert "Another request advanced this agent session" in _failure_message(next(iter(done)).result())
                assert calls == [1]

                blocked = await collect("blocked-while-provider-running")
                assert "in-flight turn" in _failure_message(blocked)
                assert calls == [1]

                release_provider.set()
                winner = await asyncio.wait_for(next(iter(pending)), timeout=10)
                assert winner[-1]["type"] == "response.completed"
                head_store = server._session_storage_provider.get_store(  # pyright: ignore[reportPrivateUsage]
                    config=server.config, platform_context=get_request_context()
                )
                head = await head_store.get(conversation_id)
                assert head is not None and "_foundry_conversation_claim" not in head.state

                following = await collect("after-claim-released")
                assert following[-1]["type"] == "response.completed"
                assert calls == [1, 2]
            finally:
                release_provider.set()
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

    async def test_failed_service_conversation_dispatch_keeps_claim(self) -> None:
        store = SessionStore()
        agent = _make_agent()
        agent.client.STORES_BY_DEFAULT = True
        agent.run = MagicMock(
            side_effect=lambda **kwargs: ResponseStream(
                _raising_updates("provider timed out"), finalizer=AgentResponse.from_updates
            )
        )
        server = _make_server(agent, session_store=store, history_source="service")
        conversation_id = "failed-service-conversation"

        async def collect(response_id: str) -> list[Any]:
            context = ResponseContext(response_id=response_id, conversation_id=conversation_id, mode_flags=MagicMock())
            return [
                event
                async for event in server._handle_response(
                    CreateResponse(input="hello", store=True), context, asyncio.Event()
                )
            ]

        with patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])):
            failed = await collect("failed-dispatch")
            blocked = await collect("retry-after-failure")

        assert _failure_message(failed) == "An internal server error occurred."
        assert "in-flight turn" in _failure_message(blocked)
        agent.run.assert_called_once()
        head = await store.get(conversation_id)
        assert head is not None and head.state["_foundry_conversation_claim"] == "failed-dispatch"

    async def test_cancelled_service_conversation_does_not_release_claim(self) -> None:
        store = SessionStore()
        started = asyncio.Event()
        stopped = asyncio.Event()
        agent = _make_agent()
        agent.client.STORES_BY_DEFAULT = True

        async def blocked() -> AsyncIterator[AgentResponseUpdate]:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
            yield AgentResponseUpdate(contents=[Content.from_text("too late")], role="assistant")

        agent.run = MagicMock(side_effect=lambda **kwargs: ResponseStream(blocked()))
        server = _make_server(agent, session_store=store, history_source="service")
        conversation_id = "cancelled-service-conversation"
        context = ResponseContext(
            response_id="cancelled-dispatch", conversation_id=conversation_id, mode_flags=MagicMock()
        )
        signal = asyncio.Event()

        async def collect(response_context: ResponseContext, cancellation: asyncio.Event) -> list[Any]:
            return [
                event
                async for event in server._handle_response(
                    CreateResponse(input="hello", store=True), response_context, cancellation
                )
            ]

        with patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])):
            pending = asyncio.create_task(collect(context, signal))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                context.client_cancelled = True
                signal.set()
                cancelled = await asyncio.wait_for(pending, timeout=5)
                assert stopped.is_set()
                assert not any(
                    isinstance(event, Mapping) and event.get("type") == "response.completed" for event in cancelled
                )
                head = await store.get(conversation_id)
                assert head is not None and head.state["_foundry_conversation_claim"] == context.response_id

                retry_context = ResponseContext(
                    response_id="retry-cancelled", conversation_id=conversation_id, mode_flags=MagicMock()
                )
                retry = await collect(retry_context, asyncio.Event())
                assert "in-flight turn" in _failure_message(retry)
                agent.run.assert_called_once()
            finally:
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending

    async def test_conversation_write_conflict_keeps_response_snapshot(self) -> None:
        store = _ConflictingConversationStore()
        await store.set("conversation-head", AgentSession())
        store.fail_conversation = True
        agent = _make_agent()
        agent.run = MagicMock(
            side_effect=lambda **kwargs: ResponseStream(
                _single_state_update(kwargs["session"]), finalizer=AgentResponse.from_updates
            )
        )
        server = _make_server(agent, session_store=store)
        context = ResponseContext(
            response_id="conflicting-response", conversation_id="conversation-head", mode_flags=MagicMock()
        )
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
        ):
            events = [
                event
                async for event in server._handle_response(CreateResponse(input="hello"), context, asyncio.Event())
            ]

        assert "Another request advanced" in _failure_message(events)
        snapshot = await store.get("conflicting-response")
        conversation_head = await store.get("conversation-head")
        assert snapshot is not None and snapshot.state["turn"] == 1
        assert conversation_head is not None and "turn" not in conversation_head.state

    async def test_http_outer_storage_is_independent_of_inner_service_history(self) -> None:
        client = _ServiceStorageRecordingClient()
        store = SessionStore()
        server = _make_server(Agent(client=client), history_source="service", session_store=store)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as http:
            stored = await http.post("/responses", json={"input": "remember me", "store": True})
            stored_id = stored.json()["id"]
            retrieved = await http.get(f"/responses/{stored_id}")
            unstored = await http.post("/responses", json={"input": "one shot", "store": False})
            missing = await http.get(f"/responses/{unstored.json()['id']}")

        assert stored.json()["status"] == "completed"
        assert retrieved.status_code == 200 and retrieved.json()["id"] == stored_id
        assert unstored.json()["status"] == "completed"
        assert missing.status_code == 404
        assert client.store_options == [True, False]
        saved = await store.get(stored_id)
        assert saved is not None and saved.service_session_id == "service-thread-1"
        assert await store.get(unstored.json()["id"]) is None

    @pytest.mark.parametrize("mode", ["service", "agent"])
    async def test_http_outer_background_polling_is_independent_of_history_source(self, mode: str) -> None:
        client = _ServiceStorageRecordingClient()
        history = [InMemoryHistoryProvider()] if mode == "agent" else []
        default_options = OpenAIChatOptions(store=False) if mode == "agent" else None
        server = _make_server(
            Agent(client=client, context_providers=history, default_options=default_options),
            session_store=SessionStore(),
            history_source=mode,
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as http:
            pending = await http.post("/responses", json={"input": "background", "store": True, "background": True})
            assert pending.status_code == 200
            response_id = pending.json()["id"]
            for _ in range(100):
                final = await http.get(f"/responses/{response_id}")
                if final.json()["status"] == "completed":
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail(f"Background response {response_id} did not finish.")
            rejected = await http.post("/responses", json={"input": "invalid", "store": False, "background": True})

        assert final.json()["id"] == response_id
        assert "service-thread-1" not in str(final.json())
        assert client.store_options == ([True] if mode == "service" else [False])
        assert rejected.status_code == 400

    async def test_http_background_polling_and_unstored_stream_use_outer_response_id(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        agent = _make_agent()

        async def updates() -> AsyncIterator[AgentResponseUpdate]:
            started.set()
            await release.wait()
            yield AgentResponseUpdate(contents=[Content.from_text("finished")], role="assistant")

        agent.run = MagicMock(
            side_effect=lambda **_kwargs: ResponseStream(updates(), finalizer=AgentResponse.from_updates)
        )
        server = _make_server(agent)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server), base_url="http://test", timeout=10
        ) as http:
            pending = await http.post("/responses", json={"input": "long", "store": True, "background": True})
            assert pending.status_code == 200
            outer_id = pending.json()["id"]
            assert pending.json()["status"] in ("queued", "in_progress")
            await asyncio.wait_for(started.wait(), timeout=5)
            release.set()
            for _ in range(100):
                result = await http.get(f"/responses/{outer_id}")
                if result.json()["status"] == "completed":
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("Outer background response did not complete.")
            stream = await http.post("/responses", json={"input": "one shot", "store": False, "stream": True})
            completed = [
                event["data"]["response"]
                for event in _parse_sse_events(stream.text)
                if event["event"] == "response.completed"
            ]
            assert len(completed) == 1
            missing = await http.get(f"/responses/{completed[0]['id']}")

        assert result.json()["id"] == outer_id
        assert "finished" in str(result.json()["output"])
        assert missing.status_code == 404
        assert agent.run.call_args_list[0].kwargs["options"].get("background") is None

    async def test_agent_history_uses_in_memory_history_from_session_store(self) -> None:
        client = _RecordingHistoryClient()
        history = InMemoryHistoryProvider()
        agent = Agent[ChatOptions](
            client=client,
            name="Agent Managed In-Memory History",
            context_providers=[history],
            default_options={"store": False},
        )
        store = SessionStore()
        server = _make_server(agent, session_store=store, history_source="agent")

        first = await _post(server, input_text="first")
        second = await _post(server, input_text="second", previous_response_id=first.json()["id"])

        assert second.json()["status"] == "completed"
        assert [[message.text for message in call] for call in client.calls] == [
            ["first"],
            ["first", "recorded", "second"],
        ]
        stored = await store.get(second.json()["id"])
        assert stored is not None
        assert history.source_id in stored.state

    async def test_client_that_ignores_disabled_storage_fails_without_saving_session(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        client = _ServiceStorageRecordingClient(honors_store=False)
        agent = Agent(client=client, name="Ignores Store Agent")
        store = SessionStore()
        server = _make_server(agent, session_store=store)

        with caplog.at_level(logging.ERROR):
            response = await _post(server, input_text="first")

        assert response.json()["status"] == "failed"
        assert "stored this turn server-side" not in caplog.text
        assert "phase=stored output validation" in caplog.text
        assert f"response_id={response.json()['id']}" in caplog.text
        assert "error_type=RuntimeError" in caplog.text
        assert await store.get(response.json()["id"]) is None

    async def test_per_service_call_persistence_preserves_function_loop_history(self) -> None:
        provider = _PerServiceCallHistoryProvider()
        client = _FunctionLoopRecordingClient(provider)
        agent = Agent(
            client=client,
            tools=[_lookup_weather],
            context_providers=[provider],
            require_per_service_call_history_persistence=True,
        )
        store = SessionStore()
        server = _make_server(agent, session_store=store)

        response = await _post(server, input_text="What's the weather in Seattle?")

        assert response.status_code == 200
        assert response.json()["status"] == "completed"
        assert len(client.calls) == 2
        assert client.saves_before_call == [0, 1]
        assert provider.save_calls == 2
        assert [content.type for message in client.calls[1] for content in message.contents] == [
            "text",
            "function_call",
            "function_result",
        ]
        assert client.calls[1][0].text == "What's the weather in Seattle?"
        assert client.calls[1][1].contents[0].call_id == "call_1"
        assert client.calls[1][2].contents[0].call_id == "call_1"

        stored = await store.get(response.json()["id"])
        assert stored is not None
        assert "_foundry_responses_history" not in stored.state

    async def test_run_saves_final_session_state(self) -> None:
        store = SessionStore()
        agent = _make_agent()

        def run(*_args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del _args
            session = kwargs["session"]
            assert isinstance(session, AgentSession)

            async def updates() -> AsyncIterator[AgentResponseUpdate]:
                session.state["run_complete"] = True
                yield AgentResponseUpdate(contents=[Content.from_text("done")], role="assistant")

            return ResponseStream(updates(), finalizer=AgentResponse.from_updates)

        agent.run = MagicMock(side_effect=run)
        server = _make_server(agent, session_store=store)

        response = await _post(server, stream=True)
        session_id = _parse_sse_events(response.text)[-1]["data"]["response"]["id"]

        stored = await store.get(session_id)

        assert stored is not None
        assert stored.state["run_complete"] is True

    async def test_failed_run_still_saves_mutated_session(self) -> None:
        store = SessionStore()
        agent = _make_agent()

        def failing_run(*_args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del _args
            session = kwargs["session"]
            assert isinstance(session, AgentSession)

            return ResponseStream(
                _raising_updates(
                    "agent failed",
                    before_raise=lambda: session.state.__setitem__("before_failure", "saved"),
                ),
                finalizer=AgentResponse.from_updates,
            )

        agent.run = MagicMock(side_effect=failing_run)
        server = _make_server(agent, session_store=store)

        response = await _post(server)
        body = response.json()
        session_id = body["id"]

        stored = await store.get(session_id)

        assert body["status"] == "failed"
        assert stored is not None
        assert stored.state["before_failure"] == "saved"

    async def test_run_save_failure_emits_failed_response(self) -> None:
        store = _FailingSessionStore()
        agent = _make_agent()

        def run(*_args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del _args
            session = kwargs["session"]
            assert isinstance(session, AgentSession)

            async def updates() -> AsyncIterator[AgentResponseUpdate]:
                session.state["run_complete"] = True
                yield AgentResponseUpdate(contents=[Content.from_text("done")], role="assistant")

            return ResponseStream(updates(), finalizer=AgentResponse.from_updates)

        agent.run = MagicMock(side_effect=run)
        server = _make_server(agent, session_store=store)

        response = await _post(server, stream=True)
        event_types = _sse_event_types(_parse_sse_events(response.text))

        assert event_types[-1] == "response.failed"
        assert "response.completed" not in event_types
        assert store.set_attempts == 1

    async def test_run_and_save_failure_emit_one_combined_failure(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        store = _FailingSessionStore()
        agent = _make_agent()

        def failing_run(*_args: Any, **_kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del _args, _kwargs

            return ResponseStream(_raising_updates("agent failed"), finalizer=AgentResponse.from_updates)

        agent.run = MagicMock(side_effect=failing_run)
        server = _make_server(agent, session_store=store)

        response = await _post(server, stream=True)
        events = _parse_sse_events(response.text)
        event_types = _sse_event_types(events)
        failed_events = [event for event in events if event["event"] == "response.failed"]

        assert event_types[-1] == "response.failed"
        assert event_types.count("response.failed") == 1
        assert "response.completed" not in event_types
        error = failed_events[0]["data"]["response"]["error"]
        assert error["message"] == "An internal server error occurred."
        assert "agent failed" not in str(failed_events)
        assert _SESSION_STORAGE_ERROR_DETAIL not in str(failed_events)
        assert _SESSION_STORAGE_ERROR_DETAIL not in caplog.text
        assert "phase=agent execution" in caplog.text
        assert "Failed to persist the Agent Framework session after an agent failure" in caplog.text

    async def test_cancellation_is_preserved_when_best_effort_save_fails(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        store = _FailingSessionStore()
        agent = _make_agent()

        def run_streaming(*_args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del _args
            session = kwargs["session"]
            assert isinstance(session, AgentSession)

            async def updates() -> AsyncIterator[AgentResponseUpdate]:
                session.state["started"] = True
                yield AgentResponseUpdate(contents=[Content.from_text("started")], role="assistant")

            return ResponseStream(updates(), finalizer=AgentResponse.from_updates)

        agent.run = MagicMock(side_effect=run_streaming)
        server = _make_server(agent, session_store=store)
        request = CreateResponse(model="m", input="hi", stream=True)
        context = ResponseContext(response_id="response-1", mode_flags=MagicMock())

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, asyncio.Event()),  # pyright: ignore[reportPrivateUsage]
            )
            await anext(handler)
            await anext(handler)
            await anext(handler)
            with pytest.raises(asyncio.CancelledError):
                await handler.athrow(asyncio.CancelledError())

        assert store.set_attempts == 1
        assert "while unwinding an interrupted request" in caplog.text

    async def test_abandoned_stream_saves_partial_session(self) -> None:
        store = SessionStore()
        agent = _make_agent()

        def run_streaming(*_args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del _args
            session = kwargs["session"]
            assert isinstance(session, AgentSession)

            async def updates() -> AsyncIterator[AgentResponseUpdate]:
                session.state["started"] = True
                yield AgentResponseUpdate(contents=[Content.from_text("started")], role="assistant")

            return ResponseStream(updates(), finalizer=AgentResponse.from_updates)

        agent.run = MagicMock(side_effect=run_streaming)
        server = _make_server(agent, session_store=store)
        request = CreateResponse(model="m", input="hi", stream=True)
        context = ResponseContext(response_id="response-1", mode_flags=MagicMock())

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, asyncio.Event()),  # pyright: ignore[reportPrivateUsage]
            )
            await anext(handler)
            await anext(handler)
            await anext(handler)
            await handler.aclose()

        stored = await store.get("response-1")
        assert stored is not None
        assert stored.state["started"] is True

    async def test_cancellation_signal_stops_streaming_without_completing(self) -> None:
        """Explicit cancel: the loop must break promptly, and the handler must not emit a
        ``response.completed`` terminal for a run it didn't finish (regression for #8564)."""
        store = SessionStore()
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("one")], role="assistant"),
                AgentResponseUpdate(contents=[Content.from_text("two")], role="assistant"),
                AgentResponseUpdate(contents=[Content.from_text("three")], role="assistant"),
            ]
        )
        server = _make_server(agent, session_store=store)
        request = CreateResponse(model="m", input="hi", stream=True)
        context = ResponseContext(response_id="response-1", mode_flags=MagicMock())
        cancellation_signal = asyncio.Event()

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, cancellation_signal),  # pyright: ignore[reportPrivateUsage]
            )
            events: list[Any] = []
            async for event in handler:
                events.append(event)
                if isinstance(event, Mapping) and event.get("type") == "response.output_text.delta":
                    break
            # Cancellation arrives after the first delta, via the explicit /cancel endpoint (both
            # the signal and its cause flag fire together); the loop must not process "two"/"three".
            context.client_cancelled = True
            cancellation_signal.set()
            events.extend([event async for event in handler])

        types = [event.get("type") for event in events if isinstance(event, Mapping)]
        assert types.count("response.output_text.delta") == 1
        assert "response.completed" not in types
        assert types[-1] == "response.output_text.delta"

        stored = await store.get("response-1")
        assert stored is not None

    async def test_cancellation_signal_during_close_drain_stops_completion(self) -> None:
        """Regression for #8564 (Copilot follow-up): the cancellation recheck must happen *after*
        draining ``tracker.close()``, not only before it. Each event that loop yields suspends the
        handler, so an explicit cancel arriving mid-drain must still suppress ``response.completed``."""
        store = SessionStore()
        agent = _make_agent(
            stream_updates=[AgentResponseUpdate(contents=[Content.from_text("done")], role="assistant")]
        )
        server = _make_server(agent, session_store=store)
        request = CreateResponse(model="m", input="hi", stream=True)
        context = ResponseContext(response_id="response-1", mode_flags=MagicMock())
        cancellation_signal = asyncio.Event()

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, cancellation_signal),  # pyright: ignore[reportPrivateUsage]
            )
            events: list[Any] = []
            async for event in handler:
                events.append(event)
                # The inner agent stream has already finished draining (so the earlier check
                # passed) by the time `tracker.close()` emits its first closing event; fire the
                # explicit cancel exactly then, mid-drain, instead of before the drain starts.
                if isinstance(event, Mapping) and event.get("type") == "response.output_text.done":
                    context.client_cancelled = True
                    cancellation_signal.set()
                    break
            events.extend([event async for event in handler])

        types = [event.get("type") for event in events if isinstance(event, Mapping)]
        assert "response.output_text.done" in types
        assert "response.completed" not in types

    async def test_steering_pressure_without_client_cancel_still_completes_normally(self) -> None:
        """Steering: ``cancellation_signal`` also fires when a steerable conversation supersedes a
        turn, but ``context.client_cancelled`` stays False for that cause (only the explicit
        /cancel endpoint or a non-background disconnect sets it). A steered turn must still drain
        ``tracker.close()`` and emit its normal terminal below so agentserver preserves the partial
        output as ``response.completed`` instead of synthesizing ``response.failed`` for it."""
        store = SessionStore()
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("one")], role="assistant"),
                AgentResponseUpdate(contents=[Content.from_text("two")], role="assistant"),
            ]
        )
        server = _make_server(agent, session_store=store)
        request = CreateResponse(model="m", input="hi", stream=True)
        context = ResponseContext(response_id="response-1", mode_flags=MagicMock())
        cancellation_signal = asyncio.Event()

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, cancellation_signal),  # pyright: ignore[reportPrivateUsage]
            )
            events: list[Any] = []
            async for event in handler:
                events.append(event)
                if isinstance(event, Mapping) and event.get("type") == "response.output_text.delta":
                    break
            # Steering pressure supersedes the turn: the signal fires with no cause flag
            # (``client_cancelled`` stays False), unlike an explicit /cancel.
            assert context.client_cancelled is False
            cancellation_signal.set()
            events.extend([event async for event in handler])

        types = [event.get("type") for event in events if isinstance(event, Mapping)]
        assert types.count("response.output_text.delta") == 1
        assert "response.completed" in types
        text_done = [e for e in events if isinstance(e, Mapping) and e.get("type") == "response.output_text.done"]
        assert any(e.get("text") == "one" for e in text_done)

        stored = await store.get("response-1")
        assert stored is not None

    async def test_cancellation_signal_preempts_stuck_agent_call(self) -> None:
        """Explicit cancel must interrupt an agent call stuck awaiting a slow model/tool
        response, not merely be checked between already-produced updates."""
        store = SessionStore()
        gate = asyncio.Event()  # Never set: simulates a model/tool call that never returns.
        cleanup_called = asyncio.Event()
        agent = _make_agent()

        async def _stream_gen() -> AsyncIterator[AgentResponseUpdate]:
            await gate.wait()
            yield AgentResponseUpdate(contents=[Content.from_text("too late")], role="assistant")

        def run_streaming(*_args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del _args, kwargs
            return ResponseStream(
                _stream_gen(),
                finalizer=AgentResponse.from_updates,
                cleanup_hooks=[cleanup_called.set],
            )

        agent.run = MagicMock(side_effect=run_streaming)
        server = _make_server(agent, session_store=store)
        request = CreateResponse(model="m", input="hi", stream=True)
        context = ResponseContext(response_id="response-1", mode_flags=MagicMock())
        cancellation_signal = asyncio.Event()

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, cancellation_signal),  # pyright: ignore[reportPrivateUsage]
            )
            await anext(handler)  # response.created
            await anext(handler)  # response.in_progress
            context.client_cancelled = True
            cancellation_signal.set()  # Fires while the agent is stuck awaiting `gate`.

            async def _drain() -> list[Any]:
                return [event async for event in handler]

            # Bounded well below `gate` never being set: proves cancellation preempted the stuck
            # call instead of only being observed after it (eventually) produced an update.
            events = await asyncio.wait_for(_drain(), timeout=1.0)

        assert events == []
        assert cleanup_called.is_set()

    async def test_consumer_failure_cancels_agent_stream_driver_task(self) -> None:
        """A crash in the consumer (`_OutputItemTracker.handle`) must not leave the background
        driver task that pumps the agent stream running as an orphaned task."""
        gate = asyncio.Event()  # Never set: would hang forever if the driver task isn't cancelled.
        agent = _make_agent()

        async def _stream_gen() -> AsyncIterator[AgentResponseUpdate]:
            yield AgentResponseUpdate(contents=[Content.from_text("first")], role="assistant")
            await gate.wait()
            yield AgentResponseUpdate(contents=[Content.from_text("too late")], role="assistant")

        def run_streaming(*_args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del _args, kwargs
            return ResponseStream(_stream_gen(), finalizer=AgentResponse.from_updates)

        agent.run = MagicMock(side_effect=run_streaming)
        server = _make_server(agent)
        request = CreateResponse(model="m", input="hi", stream=True)
        context = ResponseContext(response_id="response-1", mode_flags=MagicMock())

        tasks_before = asyncio.all_tasks()
        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
            patch.object(_OutputItemTracker, "handle", side_effect=RuntimeError("tracker exploded")),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, asyncio.Event()),  # pyright: ignore[reportPrivateUsage]
            )
            events = [event async for event in handler]

        types = [event.get("type") for event in events if isinstance(event, Mapping)]
        assert types[-1] == "response.failed"

        # Give any cancellation triggered during teardown a chance to finish propagating.
        await asyncio.sleep(0)
        leaked = asyncio.all_tasks() - tasks_before - {asyncio.current_task()}
        assert not leaked, f"driver task leaked: {leaked}"


# endregion


# region Health Check


class TestHealthCheck:
    async def test_readiness(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        server = _make_server(agent)
        transport = httpx.ASGITransport(app=server)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/readiness")
        assert resp.status_code == 200


# endregion


# region Non-streaming


@pytest.mark.xdist_group("session_isolation")
class TestNonStreaming:
    """
    Non-streaming here means that the client requested a non-streaming response, instead of
    the inner agent being run in non-streaming mode. The inner agent is always run in streaming mode, and the
    ResponsesHostServer collects the streamed updates and returns a single JSON response at the end of the
    request.

    The opposite case, where the client requested a streaming response, is tested in `TestStreaming`.
    """

    async def test_basic_text_response(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Hello!")])])
        )
        server = _make_server(agent)
        resp = await _post(server, input_text="Hi", stream=False)

        assert resp.status_code == 200
        assert "application/json" in resp.headers["content-type"]

        body = resp.json()
        assert body["object"] == "response"
        assert body["status"] == "completed"
        assert len(body["output"]) > 0

        # Find the message output item with our text
        text_found = False
        for item in body["output"]:
            assert item["type"] == "message"
            for part in item.get("content", []):
                if part.get("type") == "output_text" and part.get("text") == "Hello!":
                    text_found = True
        assert text_found, f"Expected 'Hello!' in output, got: {body['output']}"

    async def test_function_call_and_result(self) -> None:
        agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[Content.from_function_call("call_1", "get_weather", arguments='{"loc": "NYC"}')],
                    ),
                    Message(role="tool", contents=[Content.from_function_result("call_1", result="sunny")]),
                    Message(role="assistant", contents=[Content.from_text("The weather is sunny!")]),
                ]
            )
        )
        server = _make_server(agent)
        resp = await _post(server, stream=False)

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

        types = [item["type"] for item in body["output"]]
        assert "function_call" in types
        assert "function_call_output" in types
        assert "message" in types

    async def test_function_result_container_file_citation_is_added_to_output_text(self) -> None:
        resp = await _post(_make_server(_make_agent(stream_updates=_container_file_citation_updates())), stream=False)

        assert resp.status_code == 200
        messages = [item for item in resp.json()["output"] if item["type"] == "message"]
        preparing = next(
            part for message in messages for part in message["content"] if part.get("text") == "Preparing the download."
        )
        final = next(
            part for message in messages for part in message["content"] if part.get("text") == "Download result.txt"
        )
        assert preparing["annotations"] == []
        assert final["annotations"] == [_expected_container_file_citation()]

    async def test_framework_url_and_file_citations_are_added_to_output_text(self) -> None:
        source_citation = _url_citation(start_index=0, end_index=1)
        source_citation["annotated_regions_coordinate_space"] = "source"
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[
                        Content.from_text(
                            "Python sources",
                            annotations=[source_citation, _url_citation(), _file_citation()],
                        )
                    ],
                    role="assistant",
                    message_id="msg_citations",
                )
            ]
        )

        resp = await _post(_make_server(agent), stream=False)

        assert resp.status_code == 200
        message = next(item for item in resp.json()["output"] if item["type"] == "message")
        assert message["content"][0]["annotations"] == [
            _expected_url_citation(),
            _expected_file_citation(),
        ]

    async def test_latest_pending_container_file_citation_replaces_same_filename(self) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_1", "code_interpreter", arguments={})],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[_container_file_result("call_1", container_id="cntr_old", file_id="cfile_old")],
                    role="tool",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_text("Still working.")],
                    role="assistant",
                    message_id="msg_working",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_2", "code_interpreter", arguments={})],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[_container_file_result("call_2", container_id="cntr_new", file_id="cfile_new")],
                    role="tool",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_text("Download result.txt")],
                    role="assistant",
                    message_id="msg_final",
                ),
            ]
        )

        resp = await _post(_make_server(agent), stream=False)

        final_message = next(
            item
            for item in resp.json()["output"]
            if item["type"] == "message" and item["content"][0].get("text") == "Download result.txt"
        )
        assert final_message["content"][0]["annotations"] == [
            _expected_container_file_citation(container_id="cntr_new", file_id="cfile_new")
        ]

    async def test_container_file_citations_require_complete_non_overlapping_filename_matches(self) -> None:
        updates: list[AgentResponseUpdate] = []
        for suffix, filename in [
            ("a", "a"),
            ("data", "data.csv"),
            ("metadata", "metadata.csv"),
            ("report", "report.txt"),
            ("my_report", "my report.txt"),
        ]:
            updates.extend([
                AgentResponseUpdate(
                    contents=[Content.from_function_call(f"call_{suffix}", "code_interpreter", arguments={})],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[
                        _container_file_result(
                            f"call_{suffix}",
                            container_id=f"cntr_{suffix}",
                            file_id=f"cfile_{suffix}",
                            filename=filename,
                        )
                    ],
                    role="tool",
                ),
            ])
        for suffix, text in [
            ("preparing", "Preparing the download."),
            ("metadata", "Download metadata.csv"),
            ("data", "Download data.csv"),
            ("a", "Download a"),
            ("my_report", "Download my report.txt"),
            ("report", "Download report.txt"),
        ]:
            updates.append(
                AgentResponseUpdate(
                    contents=[Content.from_text(text)],
                    role="assistant",
                    message_id=f"msg_{suffix}",
                )
            )

        agent = _make_agent(stream_updates=updates)

        resp = await _post(_make_server(agent), stream=False)

        parts_by_text = {
            part["text"]: part
            for item in resp.json()["output"]
            if item["type"] == "message"
            for part in item["content"]
            if part["type"] == "output_text"
        }
        assert parts_by_text["Preparing the download."]["annotations"] == []
        assert parts_by_text["Download metadata.csv"]["annotations"] == [
            _expected_container_file_citation(
                container_id="cntr_metadata",
                file_id="cfile_metadata",
                filename="metadata.csv",
            )
        ]
        assert parts_by_text["Download data.csv"]["annotations"] == [
            _expected_container_file_citation(
                container_id="cntr_data",
                file_id="cfile_data",
                filename="data.csv",
            )
        ]
        assert parts_by_text["Download a"]["annotations"] == [
            _expected_container_file_citation(
                container_id="cntr_a",
                file_id="cfile_a",
                filename="a",
            )
        ]
        assert parts_by_text["Download my report.txt"]["annotations"] == [
            _expected_container_file_citation(
                container_id="cntr_my_report",
                file_id="cfile_my_report",
                filename="my report.txt",
            )
        ]
        assert parts_by_text["Download report.txt"]["annotations"] == [
            _expected_container_file_citation(
                container_id="cntr_report",
                file_id="cfile_report",
                filename="report.txt",
            )
        ]

    async def test_native_computer_call_and_result(self) -> None:
        item_id = IdGenerator.new_computer_call_item_id()
        actions: list[dict[str, Any]] = [
            {"type": "click", "x": 100, "y": 200},
            {"type": "keypress", "keys": ["ENTER"]},
        ]
        checks: list[ComputerSafetyCheck] = [{"id": "check-1", "code": "untrusted", "message": "Review this page."}]
        agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_computer_tool_call(
                                id=item_id, call_id="call-computer-1", actions=actions, pending_safety_checks=checks
                            )
                        ],
                    ),
                    Message(
                        role="tool",
                        contents=[
                            Content.from_computer_tool_result(
                                call_id="call-computer-1",
                                screenshot=Content.from_data(b"png-data", "image/png"),
                                acknowledged_safety_checks=[{"id": "check-1"}],
                            )
                        ],
                    ),
                ]
            )
        )
        server = _make_server(agent)

        resp = await _post(server)

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"
        call, result = body["output"]
        assert call["type"] == "computer_call"
        assert call["id"] == item_id
        assert call["call_id"] == "call-computer-1"
        assert call["actions"] == actions
        assert "action" not in call
        assert call["pending_safety_checks"] == checks
        assert result["type"] == "computer_call_output"
        assert result["call_id"] == "call-computer-1"
        assert result["output"] == {"type": "computer_screenshot", "image_url": "data:image/png;base64,cG5nLWRhdGE="}
        assert result["acknowledged_safety_checks"] == [{"id": "check-1"}]

    @pytest.mark.parametrize("stream", [False, True])
    async def test_computer_result_without_screenshot_fails_response(self, stream: bool) -> None:
        call = Content.from_computer_tool_call(
            id=IdGenerator.new_computer_call_item_id(), call_id="call-no-image", actions=[{"type": "screenshot"}]
        )
        result = Content.from_computer_tool_result(call_id="call-no-image")
        agent = _make_agent(
            response=AgentResponse(
                messages=[Message(role="assistant", contents=[call]), Message(role="tool", contents=[result])]
            )
        )

        resp = await _post(_make_server(agent), stream=stream)

        assert resp.status_code == 200
        error: dict[str, Any]
        if stream:
            events = _parse_sse_events(resp.text)
            assert _sse_event_types(events)[-1] == "response.failed"
            failed = [event for event in events if event["event"] == "response.failed"]
            assert len(failed) == 1
            error = (failed[0]["data"].get("response") or {}).get("error") or {}
        else:
            body = resp.json()
            assert body["status"] == "failed"
            error = body.get("error") or {}
        assert error.get("message") == "A computer result requires a call_id and screenshot."

    async def test_computer_items_with_provider_ids_use_valid_host_ids(self) -> None:
        call_id = "provider-computer-call"
        call = Content.from_computer_tool_call(id="cu_" + "a" * 32, call_id=call_id, actions=[{"type": "screenshot"}])
        result = Content.from_computer_tool_result(
            id="cco_" + "b" * 32,
            call_id=call_id,
            screenshot=Content.from_data(b"png", "image/png"),
        )
        agent = _make_agent(
            response=AgentResponse(
                messages=[Message(role="assistant", contents=[call]), Message(role="tool", contents=[result])]
            )
        )

        resp = await _post(_make_server(agent))

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"
        output_call, output_result = body["output"]
        assert output_call["type"] == "computer_call"
        assert IdGenerator.is_valid(output_call["id"])[0]
        assert output_call["call_id"] == call_id
        assert output_call["actions"] == [{"type": "screenshot"}]
        assert output_result["type"] == "computer_call_output"
        assert IdGenerator.is_valid(output_result["id"])[0]
        assert output_result["call_id"] == call_id
        assert result.screenshot is not None
        assert output_result["output"]["image_url"] == result.screenshot.uri

        history = [await _output_item_to_message(cast(OutputItem, item)) for item in (output_call, output_result)]
        replay = OpenAIChatClient(model="test-model", api_key="test-key")._prepare_messages_for_openai(
            history, request_uses_service_side_storage=False
        )
        assert [item["type"] for item in replay] == ["computer_call", "computer_call_output"]
        assert replay[0]["id"] == output_call["id"]
        assert replay[0]["call_id"] == replay[1]["call_id"] == call_id
        assert replay[0]["actions"] == output_call["actions"]
        assert replay[1]["output"] == output_result["output"]
        for item in replay:
            TypeAdapter(ResponseInputItemParam).validate_python(item)

    async def test_computer_items_survive_previous_response_history(self) -> None:
        item_id = IdGenerator.new_computer_call_item_id()
        actions = [{"type": "move", "x": 10, "y": 20}, {"type": "click", "x": 10, "y": 20}]
        call = Content.from_computer_tool_call(id=item_id, call_id="call-history", actions=actions)
        result = Content.from_computer_tool_result(
            call_id="call-history", screenshot=Content.from_hosted_file("file-screenshot")
        )
        agent = _make_agent(
            response=AgentResponse(
                messages=[Message(role="assistant", contents=[call]), Message(role="tool", contents=[result])]
            )
        )
        server = _make_server(agent, session_store=SessionStore())

        first = await _post(server, input_text="first")
        second = await _post(server, input_text="next", previous_response_id=first.json()["id"])

        assert first.json()["status"] == "completed"
        assert second.json()["status"] == "completed"
        prior_messages = agent.run.call_args_list[1].kwargs["messages"]
        prior_contents = [content for message in prior_messages for content in message.contents]
        previous_call = next(content for content in prior_contents if content.type == "computer_tool_call")
        previous_result = next(content for content in prior_contents if content.type == "computer_tool_result")
        assert previous_call.id == item_id
        assert previous_call.call_id == "call-history"
        assert previous_call.actions == actions
        assert previous_result.call_id == "call-history"
        assert previous_result.screenshot is not None
        assert previous_result.screenshot.file_id == "file-screenshot"

    async def test_computer_result_input_resumes_native_call_with_history(self) -> None:
        call = Content.from_computer_tool_call(
            id=IdGenerator.new_computer_call_item_id(),
            call_id="call-awaiting-screenshot",
            actions=[{"type": "click", "x": 10, "y": 20}],
            pending_safety_checks=[{"id": "check-1"}],
        )
        agent = _make_multi_response_agent([
            AgentResponse(messages=[Message(role="assistant", contents=[call])]),
            AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("done")])]),
        ])
        server = _make_server(agent, session_store=SessionStore())

        first = await _post(server, input_text="Use the computer")
        second = await _post_json(
            server,
            {
                "model": "test-model",
                "previous_response_id": first.json()["id"],
                "input": [
                    {
                        "type": "computer_call_output",
                        "call_id": "call-awaiting-screenshot",
                        "output": {"type": "computer_screenshot", "image_url": "data:image/png;base64,cG5n"},
                        "acknowledged_safety_checks": [{"id": "check-1"}],
                    }
                ],
                "stream": False,
            },
        )

        assert first.json()["status"] == "completed"
        assert second.json()["status"] == "completed"
        inputs = agent.run.call_args_list[1].kwargs["messages"]
        [past_call] = [
            content for message in inputs for content in message.contents if content.type == "computer_tool_call"
        ]
        [result_message] = [message for message in inputs if message.role == "tool"]
        [result] = result_message.contents
        assert past_call.id == call.id
        assert past_call.actions == call.actions
        assert result.type == "computer_tool_result"
        assert result.call_id == call.call_id
        assert result.screenshot is not None
        assert result.screenshot.type == "data"
        assert result.screenshot.uri == "data:image/png;base64,cG5n"
        assert result.acknowledged_safety_checks == [{"id": "check-1"}]

    async def test_function_result_omits_internal_exception(self) -> None:
        agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[Content.from_function_call("call_1", "get_weather", arguments="{}")],
                    ),
                    Message(
                        role="tool",
                        contents=[
                            Content.from_function_result(
                                "call_1",
                                result="Error: Function failed.",
                                exception=_PRIVATE_ERROR_DETAIL,
                            )
                        ],
                    ),
                ]
            )
        )

        resp = await _post(_make_server(agent), stream=False)

        assert resp.status_code == 200
        assert "Error: Function failed." in resp.text
        assert _PRIVATE_ERROR_DETAIL not in resp.text

    @pytest.mark.parametrize(
        ("result", "expected_output"),
        [
            (0, "0"),
            (False, "false"),
            ({"count": 0, "ok": False}, '{"count": 0, "ok": false}'),
        ],
    )
    async def test_function_result_serializes_json_safely(self, result: Any, expected_output: str) -> None:
        agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[Content.from_function_call("call_1", "get_value", arguments="{}")],
                    ),
                    Message(role="tool", contents=[Content.from_function_result("call_1", result=result)]),
                ]
            )
        )
        server = _make_server(agent)

        resp = await _post(server, stream=False)

        assert resp.status_code == 200
        result_item = next(item for item in resp.json()["output"] if item["type"] == "function_call_output")
        assert result_item["output"] == expected_output

    async def test_function_result_serialization_failure_falls_back_to_json_string(self) -> None:
        cyclic: dict[str, Any] = {}
        cyclic["self"] = cyclic
        agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[Content.from_function_call("call_1", "get_value", arguments="{}")],
                    ),
                    Message(
                        role="tool",
                        contents=[Content("function_result", call_id="call_1", result=cyclic)],
                    ),
                ]
            )
        )

        resp = await _post(_make_server(agent), stream=False)

        assert resp.status_code == 200
        assert resp.json()["status"] == "completed"
        result_item = next(item for item in resp.json()["output"] if item["type"] == "function_call_output")
        assert json.loads(result_item["output"]) == str(cyclic)

    async def test_shell_call_preserves_execution_limits(self) -> None:
        agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_shell_tool_call(
                                call_id="shell_1",
                                commands=["python --version"],
                                timeout_ms=30_000,
                                max_output_length=4096,
                                status="completed",
                            )
                        ],
                    )
                ]
            )
        )
        server = _make_server(agent)

        resp = await _post(server, stream=False)

        assert resp.status_code == 200
        shell_item = next(item for item in resp.json()["output"] if item["type"] == "shell_call")
        assert shell_item["action"] == {
            "commands": ["python --version"],
            "timeout_ms": 30_000,
            "max_output_length": 4096,
        }

    async def test_shell_result_preserves_outcomes(self) -> None:
        agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="tool",
                        contents=[
                            Content.from_shell_tool_result(
                                call_id="shell_1",
                                outputs=[
                                    Content.from_shell_command_output(
                                        stdout="ok",
                                        stderr="",
                                        exit_code=0,
                                        timed_out=False,
                                    ),
                                    Content.from_shell_command_output(
                                        stdout="",
                                        stderr="command failed",
                                        exit_code=3,
                                        timed_out=False,
                                    ),
                                    Content.from_shell_command_output(
                                        stdout="partial",
                                        stderr="timeout details",
                                        timed_out=True,
                                    ),
                                ],
                            )
                        ],
                    )
                ]
            )
        )

        resp = await _post(_make_server(agent), stream=False)

        assert resp.status_code == 200
        shell_item = next(item for item in resp.json()["output"] if item["type"] == "shell_call_output")
        assert shell_item["output"] == [
            {"stdout": "ok", "stderr": "", "outcome": {"type": "exit", "exit_code": 0}},
            {"stdout": "", "stderr": "command failed", "outcome": {"type": "exit", "exit_code": 3}},
            {"stdout": "partial", "stderr": "timeout details", "outcome": {"type": "timeout"}},
        ]

    async def test_hosted_mcp_call_and_result_persist_as_single_mcp_call(self) -> None:
        agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_mcp_server_tool_call(
                                call_id="mcp_abc123",
                                tool_name="search",
                                server_name="api_specs",
                                arguments='{"q": "cats"}',
                            )
                        ],
                    ),
                    Message(
                        role="tool",
                        contents=[
                            Content.from_mcp_server_tool_result(
                                call_id="mcp_abc123",
                                output=[Content.from_text(text="found 10 cats")],
                            )
                        ],
                    ),
                    Message(role="assistant", contents=[Content.from_text("I found 10 cats!")]),
                ]
            )
        )
        server = _make_server(agent)
        resp = await _post(server, stream=False)

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

        types = [item["type"] for item in body["output"]]
        assert "mcp_call" in types
        assert "custom_tool_call_output" not in types

        mcp_items = [item for item in body["output"] if item["type"] == "mcp_call"]
        assert len(mcp_items) == 1
        assert mcp_items[0]["id"] == "mcp_abc123"
        assert mcp_items[0]["output"] == "found 10 cats"

    @pytest.mark.parametrize(
        ("output", "expected_output"),
        [
            ({"count": 0, "ok": False}, {"count": 0, "ok": False}),
            ({"text": "ok", "count": 0}, {"text": "ok", "count": 0}),
            (Path("result.txt"), "result.txt"),
            ({("kind",): "value"}, "{('kind',): 'value'}"),
        ],
    )
    async def test_mcp_result_serialization_matches_with_and_without_correlated_call(
        self, output: Any, expected_output: Any
    ) -> None:
        correlated_agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_mcp_server_tool_call(
                                call_id="mcp_correlated",
                                tool_name="search",
                                server_name="api_specs",
                                arguments="{}",
                            )
                        ],
                    ),
                    Message(
                        role="tool",
                        contents=[Content.from_mcp_server_tool_result(call_id="mcp_correlated", output=output)],
                    ),
                ]
            )
        )
        uncorrelated_agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="tool",
                        contents=[Content.from_mcp_server_tool_result(call_id="mcp_uncorrelated", output=output)],
                    )
                ]
            )
        )

        correlated_response = await _post(_make_server(correlated_agent), stream=False)
        uncorrelated_response = await _post(_make_server(uncorrelated_agent), stream=False)

        assert correlated_response.status_code == 200
        assert uncorrelated_response.status_code == 200
        correlated_item = next(item for item in correlated_response.json()["output"] if item["type"] == "mcp_call")
        uncorrelated_item = next(
            item for item in uncorrelated_response.json()["output"] if item["type"] == "custom_tool_call_output"
        )
        assert correlated_item["output"] == uncorrelated_item["output"]
        assert json.loads(correlated_item["output"]) == expected_output

    async def test_reasoning_content(self) -> None:
        reasoning_id = "rs_576d207b35d96b3200pkcXkMwXAij920Wcv7WhRXiMPiLdOA63"
        agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_text_reasoning(
                                id=reasoning_id,
                                text="Let me ",
                                protected_data="encrypted-reasoning",
                            ),
                            Content.from_text_reasoning(id=reasoning_id, text="think..."),
                            Content.from_text("The answer is 42"),
                        ],
                    ),
                ]
            )
        )
        server = _make_server(agent)
        resp = await _post(server, stream=False)

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

        types = [item["type"] for item in body["output"]]
        assert "reasoning" in types
        assert "message" in types
        reasoning_items = [item for item in body["output"] if item["type"] == "reasoning"]
        assert len(reasoning_items) == 1
        assert reasoning_items[0]["id"] == reasoning_id
        assert reasoning_items[0]["encrypted_content"] == "encrypted-reasoning"
        assert [part["text"] for part in reasoning_items[0]["summary"]] == ["Let me think..."]

    async def test_empty_response(self) -> None:
        agent = _make_agent(response=AgentResponse(messages=[]))
        server = _make_server(agent)
        resp = await _post(server, stream=False)

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

    async def test_chat_options_forwarded(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("ok")])]),
            raw_agent=True,
        )
        server = _make_server(agent)
        resp = await _post(
            server,
            stream=False,
            temperature=0.5,
            top_p=0.9,
            max_output_tokens=1024,
            parallel_tool_calls=False,
        )

        assert resp.status_code == 200
        agent.run.assert_called_once()
        call_kwargs = agent.run.call_args.kwargs
        assert call_kwargs["stream"] is True
        options = call_kwargs["options"]
        assert options["temperature"] == 0.5
        assert options["top_p"] == 0.9
        assert options["max_tokens"] == 1024
        assert options["allow_multiple_tool_calls"] is False


# endregion


# region Streaming


class TestStreaming:
    """
    Streaming here means that the client requested a streaming response, and the ResponsesHostServer
    forwards the stream of updates from the inner agent to the client as a Server-Sent Events (SSE) stream.
    The inner agent is always run in streaming mode, and the ResponsesHost Server forwards the updates as
    are created, without waiting for the entire response to complete.

    The opposite case, where the client requested a non-streaming response, is tested in `TestNonStreaming`.
    """

    async def test_chat_options_forwarded(self) -> None:
        agent = _make_agent(
            stream_updates=[AgentResponseUpdate(contents=[Content.from_text("ok")], role="assistant")],
            raw_agent=True,
        )
        server = _make_server(agent)
        resp = await _post(
            server,
            stream=True,
            temperature=0.5,
            top_p=0.9,
            max_output_tokens=1024,
            parallel_tool_calls=True,
        )

        assert resp.status_code == 200
        agent.run.assert_called_once()
        call_kwargs = agent.run.call_args.kwargs
        assert call_kwargs["stream"] is True
        options = call_kwargs["options"]
        assert options["temperature"] == 0.5
        assert options["top_p"] == 0.9
        assert options["max_tokens"] == 1024
        assert options["allow_multiple_tool_calls"] is True

    async def test_basic_text_streaming(self) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("Hello ")], role="assistant"),
                AgentResponseUpdate(contents=[Content.from_text("world!")], role="assistant"),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]

        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)

        assert types[0] == "response.created"
        assert types[1] == "response.in_progress"
        assert types[-1] == "response.completed"
        assert "response.output_text.delta" in types
        assert types.count("response.output_text.delta") == 2
        assert "response.output_text.done" in types

        # Verify the accumulated text in the done event
        done_events = [e for e in events if e["event"] == "response.output_text.done"]
        assert len(done_events) == 1
        assert done_events[0]["data"]["text"] == "Hello world!"

    async def test_text_snapshot_emits_only_missing_delta(self) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_text("Hello ", merge_mode="append")],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_text("Hello world", merge_mode="replace")],
                    role="assistant",
                ),
            ]
        )

        resp = await _post(_make_server(agent), stream=True)

        events = _parse_sse_events(resp.text)
        deltas = [event["data"]["delta"] for event in events if event["event"] == "response.output_text.delta"]
        done = next(event for event in events if event["event"] == "response.output_text.done")

        assert deltas == ["Hello ", "world"]
        assert done["data"]["text"] == "Hello world"

    @pytest.mark.parametrize("replacement", ["Goodbye", "Hello"])
    async def test_divergent_or_shrinking_text_snapshot_fails_stream(self, replacement: str) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_text("Hello world", merge_mode="append")],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_text(replacement, merge_mode="replace")],
                    role="assistant",
                ),
            ]
        )

        resp = await _post(_make_server(agent), stream=True)

        events = _parse_sse_events(resp.text)
        deltas = [event["data"]["delta"] for event in events if event["event"] == "response.output_text.delta"]
        done = next(event for event in events if event["event"] == "response.output_text.done")

        assert deltas == ["Hello world"]
        assert done["data"]["text"] == "Hello world"
        assert events[-1]["event"] == "response.failed"
        assert "divergent replacement text snapshot" in events[-1]["data"]["response"]["error"]["message"]

    async def test_container_file_citation_is_consistent_across_stream_events(self) -> None:
        resp = await _post(
            _make_server(_make_agent(stream_updates=_container_file_citation_updates())),
            stream=True,
        )

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        expected_annotation = _expected_container_file_citation()

        annotation_event = next(event for event in events if event["event"] == "response.output_text.annotation.added")
        assert annotation_event["data"]["annotation"] == expected_annotation
        text_done_index = next(
            index
            for index, event in enumerate(events)
            if event["event"] == "response.output_text.done" and event["data"]["text"] == "Download result.txt"
        )
        annotation_index = events.index(annotation_event)
        content_done_index = next(
            index
            for index, event in enumerate(events)
            if event["event"] == "response.content_part.done"
            and event["data"]["part"].get("text") == "Download result.txt"
        )
        assert text_done_index < annotation_index < content_done_index

        content_done = events[content_done_index]
        assert content_done["data"]["part"]["annotations"] == [expected_annotation]

        output_done = next(
            event
            for event in events
            if event["event"] == "response.output_item.done"
            and event["data"]["item"].get("type") == "message"
            and event["data"]["item"]["content"][0].get("text") == "Download result.txt"
        )
        assert output_done["data"]["item"]["content"][0]["annotations"] == [expected_annotation]

        completed = next(event["data"]["response"] for event in events if event["event"] == "response.completed")
        final_message = next(
            item
            for item in completed["output"]
            if item["type"] == "message" and item["content"][0].get("text") == "Download result.txt"
        )
        assert final_message["content"][0]["annotations"] == [expected_annotation]

    async def test_framework_url_citation_is_consistent_across_stream_events(self) -> None:
        source_citation = _url_citation(start_index=0, end_index=1)
        source_citation["annotated_regions_coordinate_space"] = "source"
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_text("See ", annotations=[source_citation])],
                    role="assistant",
                    message_id="msg_citation",
                ),
                AgentResponseUpdate(
                    contents=[
                        Content.from_text(
                            "Python",
                            annotations=[_url_citation(start_index=4, end_index=10)],
                        )
                    ],
                    role="assistant",
                    message_id="msg_citation",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_text("", annotations=[_url_citation(start_index=4, end_index=10)])],
                    role="assistant",
                    message_id="msg_citation",
                ),
                AgentResponseUpdate(
                    contents=[
                        Content.from_text(
                            "See Python",
                            annotations=[_url_citation(start_index=4, end_index=10)],
                            merge_mode="replace",
                        )
                    ],
                    role="assistant",
                    message_id="msg_citation",
                ),
            ]
        )

        resp = await _post(_make_server(agent), stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        expected_annotation = _expected_url_citation(start_index=4, end_index=10)
        annotation_events = [event for event in events if event["event"] == "response.output_text.annotation.added"]
        assert [event["data"]["annotation"] for event in annotation_events] == [expected_annotation]

        content_done = next(event for event in events if event["event"] == "response.content_part.done")
        assert content_done["data"]["part"]["annotations"] == [expected_annotation]

        completed = next(event["data"]["response"] for event in events if event["event"] == "response.completed")
        final_message = next(item for item in completed["output"] if item["type"] == "message")
        assert final_message["content"][0]["annotations"] == [expected_annotation]

    async def test_pending_container_file_citation_survives_tracker_recovery(self) -> None:
        stream = ResponseEventStream(response_id="resp_container_file")
        stream.emit_created()
        stream.emit_in_progress()
        tracker = _OutputItemTracker(stream)

        function_call = Content.from_function_call("call_1", "code_interpreter", arguments={})
        _ = [event async for event in tracker.handle(function_call)]
        _ = [event async for event in tracker.handle(_container_file_result("call_1"))]
        _ = list(tracker.close())
        _ = stream.checkpoint()

        recovered = _OutputItemTracker(stream)
        events = [
            event
            async for event in recovered.handle(
                Content.from_text("Download result.txt"),
                message_id="msg_final",
            )
        ]
        events.extend(recovered.close())

        annotation_event = next(event for event in events if event["type"] == "response.output_text.annotation.added")
        assert annotation_event["annotation"] == _expected_container_file_citation()
        final_message = next(
            item
            for item in stream.response["output"]
            if item["type"] == "message" and item["content"][0].get("text") == "Download result.txt"
        )
        assert final_message["content"][0]["annotations"] == [_expected_container_file_citation()]

    async def test_computer_call_streaming_emits_complete_items_once(self) -> None:
        item_id = "cu_" + "a" * 32
        call = Content.from_computer_tool_call(
            id=item_id,
            call_id="call-stream",
            actions=[{"type": "scroll", "scroll_y": 100}, {"type": "screenshot"}],
            pending_safety_checks=[{"id": "check-stream"}],
        )
        result = Content.from_computer_tool_result(
            call_id="call-stream",
            screenshot=Content.from_uri("https://example.com/screenshot.png"),
            acknowledged_safety_checks=[{"id": "check-stream"}],
        )
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(contents=[call], role="assistant"),
                AgentResponseUpdate(contents=[call], role="assistant"),
                AgentResponseUpdate(contents=[result], role="tool"),
            ]
        )

        resp = await _post(_make_server(agent), stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        added = [event["data"]["item"] for event in events if event["event"] == "response.output_item.added"]
        done = [event["data"]["item"] for event in events if event["event"] == "response.output_item.done"]
        assert [item["type"] for item in added] == ["computer_call", "computer_call_output"]
        assert [item["type"] for item in done] == ["computer_call", "computer_call_output"]
        assert IdGenerator.is_valid(done[0]["id"])[0]
        assert done[0]["actions"] == call.actions
        assert done[0]["pending_safety_checks"] == [{"id": "check-stream"}]
        assert done[1]["call_id"] == call.call_id
        assert done[1]["output"]["image_url"] == "https://example.com/screenshot.png"
        assert done[1]["acknowledged_safety_checks"] == [{"id": "check-stream"}]

    async def test_usage_is_aggregated_in_completed_response(self, caplog: pytest.LogCaptureFixture) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("Hello ")], role="assistant"),
                AgentResponseUpdate(
                    contents=[
                        Content.from_usage({
                            "input_token_count": 10,
                            "output_token_count": 2,
                            "total_token_count": 12,
                            "cache_read_input_token_count": 3,
                            "cache_creation_input_token_count": 4,
                            "reasoning_output_token_count": 1,
                        })
                    ],
                    role="assistant",
                ),
                AgentResponseUpdate(contents=[Content.from_text("world!")], role="assistant"),
                AgentResponseUpdate(
                    contents=[
                        Content.from_usage({
                            "input_token_count": 5,
                            "output_token_count": 4,
                            "total_token_count": 9,
                            "cache_read_input_token_count": 2,
                            "cache_creation_input_token_count": 1,
                            "reasoning_output_token_count": 2,
                        })
                    ],
                    role="assistant",
                ),
            ]
        )
        server = _make_server(agent)

        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)
        assert types[-1] == "response.completed"
        assert types.count("response.output_item.added") == 1
        assert types.count("response.output_text.delta") == 2
        completed = events[-1]["data"]["response"]
        assert completed["usage"] == {
            "input_tokens": 15,
            "input_tokens_details": {"cached_tokens": 5, "cache_write_tokens": 5},
            "output_tokens": 6,
            "output_tokens_details": {"reasoning_tokens": 3},
            "total_tokens": 21,
        }
        assert "Content type 'usage' is not supported yet" not in caplog.text

    @pytest.mark.parametrize(
        ("merge_modes", "expected"),
        [
            pytest.param(
                ("replace", "replace"),
                {"input_tokens": 250, "output_tokens": 25, "total_tokens": 275},
                id="replace-snapshots",
            ),
            pytest.param(
                ("append", "append"),
                {"input_tokens": 350, "output_tokens": 35, "total_tokens": 385},
                id="append-increments",
            ),
            pytest.param(
                ("append", "replace"),
                {"input_tokens": 250, "output_tokens": 25, "total_tokens": 275},
                id="replace-after-append",
            ),
        ],
    )
    async def test_usage_honors_merge_mode(
        self,
        merge_modes: tuple[Literal["append", "replace"], Literal["append", "replace"]],
        expected: dict[str, int],
    ) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("Hello")], role="assistant"),
                *(
                    AgentResponseUpdate(
                        contents=[
                            Content.from_usage(
                                {
                                    "input_token_count": input_tokens,
                                    "output_token_count": input_tokens // 10,
                                    "total_token_count": input_tokens + input_tokens // 10,
                                },
                                merge_mode=merge_mode,
                            )
                        ],
                        role="assistant",
                    )
                    for input_tokens, merge_mode in zip((100, 250), merge_modes, strict=True)
                ),
            ]
        )

        resp = await _post(_make_server(agent), stream=True)

        assert resp.status_code == 200
        completed = _parse_sse_events(resp.text)[-1]["data"]["response"]
        assert {key: completed["usage"][key] for key in expected} == expected

    @pytest.mark.parametrize("stream", [False, True])
    async def test_usage_snapshots_span_provider_response_ids(self, stream: bool) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[
                        Content.from_usage(
                            {
                                "input_token_count": tokens,
                                "output_token_count": tokens // 10,
                                "total_token_count": tokens + tokens // 10,
                            },
                            merge_mode="replace",
                        )
                    ],
                    role="assistant",
                    author_name=author_name,
                    response_id=response_id,
                )
                for tokens, response_id, author_name in (
                    (100, "first", "agent"),
                    (250, "second", None),
                    (260, None, "agent"),
                )
            ]
        )

        resp = await _post(_make_server(agent), stream=stream)

        assert resp.status_code == 200
        completed = _parse_sse_events(resp.text)[-1]["data"]["response"] if stream else resp.json()
        assert completed["usage"]["input_tokens"] == 260
        assert completed["usage"]["output_tokens"] == 26
        assert completed["usage"]["total_tokens"] == 286

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("correct_final_usage", [False, True])
    async def test_function_loop_usage_across_provider_turns(self, stream: bool, correct_final_usage: bool) -> None:
        class _UsageClient(FunctionInvocationLayer[Any], ChatMiddlewareLayer[Any], BaseChatClient[Any]):
            def __init__(self) -> None:
                super().__init__(middleware=[])
                self.calls = 0

            def _inner_get_response(
                self,
                *,
                messages: Sequence[Message],
                stream: bool,
                options: Mapping[str, Any],
                **kwargs: Any,
            ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
                assert stream
                self.calls += 1
                call_number = self.calls

                async def updates() -> AsyncIterator[ChatResponseUpdate]:
                    if call_number == 1:
                        yield ChatResponseUpdate(
                            contents=[
                                Content.from_function_call(
                                    "call_1", "lookup_weather", arguments='{"location": "Seattle"}'
                                )
                            ],
                            role="assistant",
                            response_id="provider-first",
                        )
                    else:
                        yield ChatResponseUpdate(
                            contents=[Content.from_text("done")], role="assistant", response_id="provider-second"
                        )
                    yield ChatResponseUpdate(
                        contents=[
                            Content.from_usage(
                                {
                                    "input_token_count": 3 if call_number == 1 else 5,
                                    "output_token_count": 2 if call_number == 1 else 4,
                                },
                                merge_mode="replace",
                            )
                        ],
                        response_id="provider-first" if call_number == 1 else "provider-second",
                    )

                def finalize(updates: Sequence[ChatResponseUpdate]) -> ChatResponse:
                    response = ChatResponse.from_updates(updates)
                    if correct_final_usage and call_number == 2:
                        response.usage_details = UsageDetails(input_token_count=7, output_token_count=5)
                    return response

                return ResponseStream(updates(), finalizer=finalize)

        client = _UsageClient()
        agent = Agent(client=client, tools=[_lookup_weather])
        resp = await _post(_make_server(agent), stream=stream)

        assert resp.status_code == 200
        completed = _parse_sse_events(resp.text)[-1]["data"]["response"] if stream else resp.json()
        assert client.calls == 2
        assert completed["usage"]["input_tokens"] == (10 if correct_final_usage else 8)
        assert completed["usage"]["output_tokens"] == (7 if correct_final_usage else 6)
        assert completed["usage"]["total_tokens"] == (17 if correct_final_usage else 14)

    async def test_function_call_streaming(self) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_1", "search", arguments='{"q":')],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_1", "search", arguments=' "hello"}')],
                    role="assistant",
                ),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)

        assert types[0] == "response.created"
        assert types[-1] == "response.completed"
        assert types.count("response.function_call_arguments.delta") == 2
        assert "response.function_call_arguments.done" in types

        # Verify accumulated arguments
        args_done = [e for e in events if e["event"] == "response.function_call_arguments.done"]
        assert len(args_done) == 1
        assert args_done[0]["data"]["arguments"] == '{"q": "hello"}'

    async def test_function_call_replace_snapshot_not_appended(self) -> None:
        """A ``replace`` snapshot (function_call_arguments.done) must not be appended after streamed fragments."""
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_1", "get_weather", arguments="{", merge_mode="append")],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[
                        Content.from_function_call(
                            "call_1", "get_weather", arguments='"location":"Seattle"}', merge_mode="append"
                        )
                    ],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[
                        Content.from_function_call(
                            "call_1", "get_weather", arguments='{"location":"Seattle"}', merge_mode="replace"
                        )
                    ],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_function_result("call_1", result="The weather in Seattle is sunny.")],
                    role="assistant",
                ),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)

        # Two fragment deltas only; the replace snapshot equals the accumulated
        # fragments, so it must NOT be re-emitted as a third delta.
        assert types.count("response.function_call_arguments.delta") == 2

        args_done = [e for e in events if e["event"] == "response.function_call_arguments.done"]
        assert len(args_done) == 1
        assert args_done[0]["data"]["arguments"] == '{"location":"Seattle"}'

        completed = events[-1]["data"]["response"]
        fc_item = next(item for item in completed["output"] if item["type"] == "function_call")
        assert fc_item["arguments"] == '{"location":"Seattle"}'
        assert fc_item["status"] == "completed"

    async def test_function_call_replace_snapshot_extends_fragments(self) -> None:
        """When the replace snapshot carries more than the streamed fragments, only the unsent suffix streams."""
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[
                        Content.from_function_call("call_2", "get_weather", arguments='{"loc', merge_mode="append")
                    ],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[
                        Content.from_function_call(
                            "call_2", "get_weather", arguments='{"location":"Seattle"}', merge_mode="replace"
                        )
                    ],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_function_result("call_2", result="The weather in Seattle is sunny.")],
                    role="assistant",
                ),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)

        args_deltas = [e for e in events if e["event"] == "response.function_call_arguments.delta"]
        assert [e["data"]["delta"] for e in args_deltas] == ['{"loc', 'ation":"Seattle"}']

        args_done = [e for e in events if e["event"] == "response.function_call_arguments.done"]
        assert len(args_done) == 1
        assert args_done[0]["data"]["arguments"] == '{"location":"Seattle"}'

    async def test_function_call_replace_snapshot_without_fragments(self) -> None:
        """A replace snapshot with no prior fragments streams the whole snapshot once as the delta."""
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[
                        Content.from_function_call(
                            "call_3", "get_weather", arguments='{"location":"Seattle"}', merge_mode="replace"
                        )
                    ],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_function_result("call_3", result="Sunny.")],
                    role="assistant",
                ),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)

        args_deltas = [e for e in events if e["event"] == "response.function_call_arguments.delta"]
        assert [e["data"]["delta"] for e in args_deltas] == ['{"location":"Seattle"}']

        args_done = [e for e in events if e["event"] == "response.function_call_arguments.done"]
        assert len(args_done) == 1
        assert args_done[0]["data"]["arguments"] == '{"location":"Seattle"}'

    async def test_function_call_divergent_snapshot_fails_stream(self) -> None:
        """A replace snapshot that is not an extension of the fragments fails the stream, like text does."""
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[
                        Content.from_function_call("call_4", "get_weather", arguments='{"a":1', merge_mode="append")
                    ],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[
                        Content.from_function_call("call_4", "get_weather", arguments='{"b":2}', merge_mode="replace")
                    ],
                    role="assistant",
                ),
            ]
        )

        resp = await _post(_make_server(agent), stream=True)

        events = _parse_sse_events(resp.text)
        assert events[-1]["event"] == "response.failed"
        assert "divergent replacement text snapshot" in events[-1]["data"]["response"]["error"]["message"]

    async def test_function_call_without_arguments_emits_no_empty_delta(self) -> None:
        """A call with no arguments closes with empty arguments and emits no empty delta event."""
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_5", "ping")],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_function_result("call_5", result="pong")],
                    role="assistant",
                ),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)

        assert "response.function_call_arguments.delta" not in _sse_event_types(events)
        args_done = [e for e in events if e["event"] == "response.function_call_arguments.done"]
        assert len(args_done) == 1
        assert args_done[0]["data"]["arguments"] == ""

    async def test_non_streaming_function_call_replace_snapshot_not_appended(self) -> None:
        """Non-streaming requests collect the same streamed updates; arguments stay the single snapshot."""
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_6", "get_weather", arguments="{", merge_mode="append")],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[
                        Content.from_function_call(
                            "call_6", "get_weather", arguments='{"location":"Seattle"}', merge_mode="replace"
                        )
                    ],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_function_result("call_6", result="Sunny.")],
                    role="assistant",
                ),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=False)

        assert resp.status_code == 200
        fc_items = [item for item in resp.json()["output"] if item["type"] == "function_call"]
        assert len(fc_items) == 1
        assert fc_items[0]["arguments"] == '{"location":"Seattle"}'

    async def test_function_result_omits_internal_exception(self) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    role="assistant",
                    contents=[Content.from_function_call("call_1", "get_weather", arguments="{}")],
                ),
                AgentResponseUpdate(
                    role="tool",
                    contents=[
                        Content.from_function_result(
                            "call_1",
                            result="Error: Function failed.",
                            exception=_PRIVATE_ERROR_DETAIL,
                        )
                    ],
                ),
            ]
        )

        resp = await _post(_make_server(agent), stream=True)

        assert resp.status_code == 200
        assert "Error: Function failed." in resp.text
        assert _PRIVATE_ERROR_DETAIL not in resp.text

    @pytest.mark.parametrize(("arguments", "expected_count"), [(None, 1), ("", 2)])
    async def test_declaration_only_metadata_replay_requires_none_arguments(
        self, arguments: str | None, expected_count: int
    ) -> None:
        metadata = Content.from_function_call("call_1", "search", arguments=arguments)
        metadata.id = "call_1"
        metadata.user_input_request = True
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_1", "search", arguments='{"q": "hello"}')],
                    role="assistant",
                ),
                AgentResponseUpdate(contents=[Content.from_text("Waiting for the result")], role="assistant"),
                AgentResponseUpdate(contents=[metadata], role="assistant"),
            ]
        )
        server = _make_server(agent)

        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        function_items = [
            event
            for event in events
            if event["event"] == "response.output_item.added" and event["data"]["item"]["type"] == "function_call"
        ]
        assert len(function_items) == expected_count

    async def test_function_call_id_can_be_reused_after_terminal_result(self) -> None:
        reused_call = Content.from_function_call("call_1", "search", arguments=None)
        reused_call.id = "call_1"
        reused_call.user_input_request = True
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_1", "search", arguments='{"q": "first"}')],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_function_result("call_1", result="first result")],
                    role="tool",
                ),
                AgentResponseUpdate(contents=[reused_call], role="assistant"),
            ]
        )
        server = _make_server(agent)

        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        function_items = [
            event
            for event in events
            if event["event"] == "response.output_item.added" and event["data"]["item"]["type"] == "function_call"
        ]
        assert [event["data"]["item"]["call_id"] for event in function_items] == ["call_1", "call_1"]

    async def test_function_call_streaming_serializes_dataclass_arguments(self) -> None:
        @dataclass
        class HandoffLikeRequest:
            agent_response: AgentResponse

        request = HandoffLikeRequest(
            agent_response=AgentResponse(
                messages=[Message(role="assistant", contents=[Content.from_text("Need more details")])]
            )
        )
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_1", "handoff_to_refund", arguments=request.__dict__)],
                    role="assistant",
                ),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        args_done = [e for e in events if e["event"] == "response.function_call_arguments.done"]
        assert len(args_done) == 1

        payload = json.loads(args_done[0]["data"]["arguments"])
        assert payload["agent_response"]["type"] == "agent_response"
        assert payload["agent_response"]["messages"][0]["contents"][0]["text"] == "Need more details"

    async def test_alternating_text_and_function_call(self) -> None:
        agent = _make_agent(
            stream_updates=[
                # Text deltas
                AgentResponseUpdate(contents=[Content.from_text("Let me ")], role="assistant"),
                AgentResponseUpdate(contents=[Content.from_text("search...")], role="assistant"),
                # Function call argument deltas
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_1", "search", arguments='{"q":')],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_1", "search", arguments=' "x"}')],
                    role="assistant",
                ),
                # More text deltas
                AgentResponseUpdate(contents=[Content.from_text("Found ")], role="assistant"),
                AgentResponseUpdate(contents=[Content.from_text("it!")], role="assistant"),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)

        assert types[0] == "response.created"
        assert types[-1] == "response.completed"

        # 4 text deltas + 2 function call argument deltas
        assert types.count("response.output_text.delta") == 4
        assert types.count("response.function_call_arguments.delta") == 2

        # 3 distinct output items (text, fc, text)
        assert types.count("response.output_item.added") == 3
        assert types.count("response.output_item.done") == 3

        # Verify accumulated content
        text_done = [e for e in events if e["event"] == "response.output_text.done"]
        assert len(text_done) == 2
        assert text_done[0]["data"]["text"] == "Let me search..."
        assert text_done[1]["data"]["text"] == "Found it!"

        args_done = [e for e in events if e["event"] == "response.function_call_arguments.done"]
        assert len(args_done) == 1
        assert args_done[0]["data"]["arguments"] == '{"q": "x"}'

    async def test_reasoning_then_text_streaming(self) -> None:
        reasoning_id = "rs_576d207b35d96b3200pkcXkMwXAij920Wcv7WhRXiMPiLdOA63"
        agent = _make_agent(
            stream_updates=[
                # Reasoning deltas
                AgentResponseUpdate(
                    contents=[Content.from_text_reasoning(id=reasoning_id, text="Let me ")], role="assistant"
                ),
                AgentResponseUpdate(
                    contents=[Content.from_text_reasoning(id=reasoning_id, text="think...")], role="assistant"
                ),
                AgentResponseUpdate(
                    contents=[
                        Content.from_text_reasoning(
                            id=reasoning_id,
                            text="",
                            protected_data="encrypted-reasoning",
                        )
                    ],
                    role="assistant",
                ),
                # Text deltas
                AgentResponseUpdate(contents=[Content.from_text("The answer ")], role="assistant"),
                AgentResponseUpdate(contents=[Content.from_text("is 42")], role="assistant"),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)

        assert types[0] == "response.created"
        assert types[-1] == "response.completed"
        # Reasoning + text = 2 output items
        assert types.count("response.output_item.added") == 2
        assert types.count("response.output_item.done") == 2
        assert types.count("response.output_text.delta") == 2

        # Verify accumulated text
        text_done = [e for e in events if e["event"] == "response.output_text.done"]
        assert len(text_done) == 1
        assert text_done[0]["data"]["text"] == "The answer is 42"
        reasoning_done = [
            event
            for event in events
            if event["event"] == "response.output_item.done" and event["data"]["item"]["type"] == "reasoning"
        ]
        assert len(reasoning_done) == 1
        assert reasoning_done[0]["data"]["item"]["id"] == reasoning_id
        assert reasoning_done[0]["data"]["item"]["encrypted_content"] == "encrypted-reasoning"

    async def test_empty_streaming(self) -> None:
        agent = _make_agent(stream_updates=[])
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)

        assert types == ["response.created", "response.in_progress", "response.completed"]

    async def test_mixed_contents_in_single_update(self) -> None:
        """Text and function call in one update switches builder mid-update."""
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[
                        Content.from_text("Let me search"),
                        Content.from_function_call("call_1", "search", arguments='{"q": "test"}'),
                    ],
                    role="assistant",
                ),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)

        assert "response.output_text.delta" in types
        assert "response.output_text.done" in types
        assert "response.function_call_arguments.delta" in types
        assert "response.function_call_arguments.done" in types

    async def test_different_function_call_ids_produce_separate_items(self) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_1", "func_a", arguments='{"x":1}')],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[Content.from_function_call("call_2", "func_b", arguments='{"y":2}')],
                    role="assistant",
                ),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)

        # Two separate function call items
        assert types.count("response.output_item.added") == 2
        assert types.count("response.function_call_arguments.done") == 2

    async def test_mcp_tool_call_streaming(self) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[
                        Content(
                            type="mcp_server_tool_call",
                            server_name="my_server",
                            tool_name="search",
                            arguments='{"query":',
                        )
                    ],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[
                        Content(
                            type="mcp_server_tool_call",
                            server_name="my_server",
                            tool_name="search",
                            arguments=' "test"}',
                        )
                    ],
                    role="assistant",
                ),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)

        assert types[0] == "response.created"
        assert types[-1] == "response.completed"
        assert "response.output_item.added" in types
        assert "response.output_item.done" in types

    async def test_mcp_tool_call_and_result_streaming_emit_single_completed_mcp_call(self) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[
                        Content.from_mcp_server_tool_call(
                            call_id="mcp_abc123",
                            tool_name="search",
                            server_name="api_specs",
                            arguments='{"q":',
                        )
                    ],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[
                        Content.from_mcp_server_tool_call(
                            call_id="mcp_abc123",
                            tool_name="search",
                            server_name="api_specs",
                            arguments=' "cats"}',
                        )
                    ],
                    role="assistant",
                ),
                AgentResponseUpdate(
                    contents=[
                        Content.from_mcp_server_tool_result(
                            call_id="mcp_abc123",
                            output=[Content.from_text(text="found 10 cats")],
                        )
                    ],
                    role="tool",
                ),
            ]
        )
        server = _make_server(agent)
        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        done_events = [e for e in events if e["event"] == "response.output_item.done"]
        assert len(done_events) == 1
        assert done_events[0]["data"]["item"]["type"] == "mcp_call"
        assert done_events[0]["data"]["item"]["id"] == "mcp_abc123"
        assert done_events[0]["data"]["item"]["output"] == "found 10 cats"


# endregion


# region _output_item_to_message conversion


class TestOutputItemToMessage:
    """Tests for _output_item_to_message covering all supported OutputItem types."""

    async def test_output_message(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemOutputMessage, OutputMessageContentOutputTextContent

        item = cast(
            OutputItemOutputMessage,
            {
                "type": "output_message",
                "role": "assistant",
                "content": [cast(OutputMessageContentOutputTextContent, {"type": "output_text", "text": "hello"})],
                "status": "completed",
                "id": "msg-1",
            },
        )
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert len(msg.contents) == 1
        assert msg.contents[0].type == "text"
        assert msg.contents[0].text == "hello"

    async def test_message(self) -> None:
        from azure.ai.agentserver.responses.models import MessageContentInputTextContent, OutputItemMessage

        item = cast(
            OutputItemMessage,
            {
                "type": "message",
                "role": "user",
                "content": [MessageContentInputTextContent({"type": "input_text", "text": "hi"})],
            },
        )
        msg = await _output_item_to_message(item)
        assert msg.role == "user"
        assert len(msg.contents) == 1
        assert msg.contents[0].text == "hi"

    async def test_function_call(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemFunctionToolCall

        item = OutputItemFunctionToolCall({
            "type": "function_call",
            "call_id": "call_1",
            "name": "get_weather",
            "arguments": '{"city": "NYC"}',
            "status": "completed",
            "id": "fc-1",
        })
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_call"
        assert msg.contents[0].call_id == "call_1"
        assert msg.contents[0].name == "get_weather"
        assert msg.contents[0].status == "completed"
        assert msg.contents[0].additional_properties["openai"]["item_id"] == "fc-1"
        assert msg.contents[0].additional_properties["fc_id"] == "fc-1"
        assert msg.contents[0].informational_only is False

    async def test_function_call_output(self) -> None:
        from azure.ai.agentserver.responses.models import FunctionCallOutputItemParam

        item = FunctionCallOutputItemParam({"type": "function_call_output", "call_id": "call_1", "output": "sunny"})
        msg = await _output_item_to_message(item)  # type: ignore[arg-type] # ty: ignore[invalid-argument-type]
        assert msg.role == "tool"
        assert msg.contents[0].type == "function_result"
        assert msg.contents[0].call_id == "call_1"
        assert msg.contents[0].result == "sunny"

    async def test_function_call_output_structured_result_is_json(self) -> None:
        item = cast(
            OutputItem,
            {
                "type": "function_call_output",
                "call_id": "call_2",
                "output": {"count": 0, "ok": False},
            },
        )

        msg = await _output_item_to_message(item)

        assert json.loads(msg.contents[0].result) == {"count": 0, "ok": False}

    async def test_function_call_output_without_call_id_raises(self) -> None:
        from azure.ai.agentserver.responses.models import FunctionCallOutputItemParam

        item = FunctionCallOutputItemParam({"type": "function_call_output", "output": "sunny"})
        with pytest.raises(ValueError, match="missing a call_id"):
            await _output_item_to_message(item)  # type: ignore[arg-type] # ty: ignore[invalid-argument-type]

    async def test_reasoning(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemReasoningItem, SummaryTextContent

        item = OutputItemReasoningItem({
            "type": "reasoning",
            "id": "r-1",
            "encrypted_content": "encrypted-reasoning",
            "summary": [SummaryTextContent({"type": "summary_text", "text": "thinking hard"})],
        })
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert len(msg.contents) == 1
        assert msg.contents[0].type == "text_reasoning"
        assert msg.contents[0].id == "r-1"
        assert msg.contents[0].text == "thinking hard"
        assert msg.contents[0].protected_data == "encrypted-reasoning"

    async def test_reasoning_no_summary(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemReasoningItem

        item = cast(OutputItemReasoningItem, {"type": "reasoning", "id": "r-2"})
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert len(msg.contents) == 1
        assert msg.contents[0].type == "text_reasoning"
        assert msg.contents[0].id == "r-2"
        assert msg.contents[0].text is None

    async def test_mcp_call(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemMcpToolCall

        item = OutputItemMcpToolCall({
            "type": "mcp_call",
            "id": "mcp-1",
            "server_label": "my_server",
            "name": "search",
            "arguments": '{"q": "test"}',
        })
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "mcp_server_tool_call"
        assert msg.contents[0].server_name == "my_server"
        assert msg.contents[0].tool_name == "search"

    async def test_mcp_call_with_output_reconstructs_mcp_result_content(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemMcpToolCall

        item = OutputItemMcpToolCall({
            "type": "mcp_call",
            "id": "mcp-1",
            "server_label": "my_server",
            "name": "search",
            "arguments": '{"q": "test"}',
            "output": "found 10 cats",
        })
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert len(msg.contents) == 2
        assert msg.contents[0].type == "mcp_server_tool_call"
        assert msg.contents[1].type == "mcp_server_tool_result"
        assert msg.contents[1].output == "found 10 cats"

    async def test_mcp_approval_request(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemMcpApprovalRequest

        saved = _make_function_approval_request_content(request_id="apr-1")
        storage = _function_approval_store(saved)

        item = OutputItemMcpApprovalRequest({
            "type": "mcp_approval_request",
            "id": "apr-1",
            "server_label": "srv",
            "name": "dangerous_tool",
            "arguments": "{}",
        })
        msg = await _output_item_to_message(item, approval_storage=storage)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_approval_request"

    async def test_mcp_approval_response(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemMcpApprovalResponseResource

        saved = _make_function_approval_request_content(request_id="apr-1")
        storage = _function_approval_store(saved)

        item = OutputItemMcpApprovalResponseResource({
            "type": "mcp_approval_response",
            "id": "resp-1",
            "approval_request_id": "apr-1",
            "approve": True,
        })
        msg = await _output_item_to_message(item, approval_storage=storage)
        assert msg.role == "user"
        assert msg.contents[0].type == "function_approval_response"
        assert msg.contents[0].approved is True

    async def test_code_interpreter_call(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemCodeInterpreterToolCall

        item = OutputItemCodeInterpreterToolCall({
            "type": "code_interpreter_call",
            "id": "ci-1",
            "status": "completed",
            "container_id": "c-1",
            "code": "print('hi')",
            "outputs": [],
        })
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "code_interpreter_tool_call"

    async def test_image_generation_call(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemImageGenToolCall

        item = cast(
            OutputItemImageGenToolCall,
            {"type": "image_generation_call", "id": "ig-1", "status": "completed"},
        )
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "image_generation_tool_call"

    async def test_shell_call(self) -> None:
        item = cast(
            OutputItem,
            {
                "type": "shell_call",
                "id": "sc-1",
                "call_id": "call_sc",
                "action": {"commands": ["ls", "-la"], "timeout_ms": 5000, "max_output_length": 1024},
                "status": "completed",
                "environment": {"type": "local"},
            },
        )
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "shell_tool_call"
        assert msg.contents[0].commands == ["ls", "-la"]
        assert msg.contents[0].call_id == "call_sc"
        assert msg.contents[0].timeout_ms == 5000
        assert msg.contents[0].max_output_length == 1024

    async def test_shell_call_output(self) -> None:
        from azure.ai.agentserver.responses.models import (
            FunctionShellCallOutputContent,
            OutputItemFunctionShellCallOutput,
        )

        output: FunctionShellCallOutputContent = {
            "stdout": "file.txt",
            "stderr": "warning",
            "outcome": {"type": "exit", "exit_code": 3},
        }
        item: OutputItemFunctionShellCallOutput = {
            "type": "shell_call_output",
            "id": "sco-1",
            "call_id": "call_sc",
            "status": "completed",
            "output": [output],
            "max_output_length": 1024,
        }
        msg = await _output_item_to_message(item)
        assert msg.role == "tool"
        assert msg.contents[0].type == "shell_tool_result"
        assert msg.contents[0].call_id == "call_sc"
        assert msg.contents[0].outputs is not None
        assert msg.contents[0].outputs[0].stdout == "file.txt"
        assert msg.contents[0].outputs[0].stderr == "warning"
        assert msg.contents[0].outputs[0].exit_code == 3
        assert msg.contents[0].outputs[0].timed_out is False

    async def test_shell_call_output_preserves_timeout(self) -> None:
        from azure.ai.agentserver.responses.models import (
            FunctionShellCallOutputContent,
            OutputItemFunctionShellCallOutput,
        )

        output: FunctionShellCallOutputContent = {
            "stdout": "partial",
            "stderr": "timeout details",
            "outcome": {"type": "timeout"},
        }
        item: OutputItemFunctionShellCallOutput = {
            "type": "shell_call_output",
            "id": "sco-timeout",
            "call_id": "call_timeout",
            "status": "completed",
            "output": [output],
            "max_output_length": 1024,
        }

        msg = await _output_item_to_message(item)

        assert msg.contents[0].outputs is not None
        assert msg.contents[0].outputs[0].stdout == "partial"
        assert msg.contents[0].outputs[0].stderr == "timeout details"
        assert msg.contents[0].outputs[0].exit_code is None
        assert msg.contents[0].outputs[0].timed_out is True

    async def test_local_shell_call(self) -> None:
        from azure.ai.agentserver.responses.models import LocalShellExecAction, OutputItemLocalShellToolCall

        item = OutputItemLocalShellToolCall({
            "type": "local_shell_call",
            "id": "lsc-1",
            "call_id": "call_lsc",
            "action": LocalShellExecAction({
                "type": "exec",
                "command": ["echo", "hello"],
                "timeout_ms": 5000,
                "env": {},
            }),
            "status": "completed",
        })
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "shell_tool_call"
        assert msg.contents[0].commands == ["echo", "hello"]
        assert msg.contents[0].timeout_ms == 5000

    async def test_local_shell_call_output(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemLocalShellToolCallOutput

        item = OutputItemLocalShellToolCallOutput({
            "type": "local_shell_call_output",
            "id": "lsco-1",
            "output": "hello\n",
        })
        msg = await _output_item_to_message(item)
        assert msg.role == "tool"
        assert msg.contents[0].type == "shell_tool_result"

    async def test_file_search_call(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemFileSearchToolCall

        item = OutputItemFileSearchToolCall({
            "type": "file_search_call",
            "id": "fs-1",
            "status": "completed",
            "queries": ["what is AI"],
        })
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_call"
        assert msg.contents[0].name == "file_search"
        assert '"what is AI"' in (msg.contents[0].arguments or "")
        assert msg.contents[0].informational_only is True
        assert msg.contents[0].hosted is True

    async def test_web_search_call(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemWebSearchToolCall, WebSearchActionSearch

        item = OutputItemWebSearchToolCall({
            "type": "web_search_call",
            "id": "ws-1",
            "status": "completed",
            "action": WebSearchActionSearch({"type": "search", "query": "test"}),
        })
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_call"
        assert msg.contents[0].name == "web_search"
        assert msg.contents[0].informational_only is True
        assert msg.contents[0].hosted is True

    async def test_computer_call(self) -> None:
        item = cast(
            OutputItem,
            {
                "type": "computer_call",
                "id": "cc-1",
                "call_id": "call_cc",
                "action": {"type": "click"},
                "pending_safety_checks": [],
                "status": "completed",
            },
        )
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "computer_tool_call"
        assert msg.contents[0].id == "cc-1"
        assert msg.contents[0].call_id == "call_cc"
        assert msg.contents[0].actions == [{"type": "click"}]
        assert msg.contents[0].additional_properties["openai"]["computer_action_format"] == "single"
        assert msg.contents[0].additional_properties["computer_action_format"] == "single"
        assert msg.contents[0].user_input_request is True

    async def test_computer_call_output(self) -> None:
        item = cast(
            OutputItem,
            {
                "type": "computer_call_output",
                "call_id": "call_cc",
                "output": {
                    "type": "computer_screenshot",
                    "image_url": "data:image/png;base64,abc",
                },
            },
        )
        msg = await _output_item_to_message(item)
        assert msg.role == "tool"
        assert msg.contents[0].type == "computer_tool_result"
        assert msg.contents[0].call_id == "call_cc"
        assert msg.contents[0].screenshot is not None
        assert msg.contents[0].screenshot.type == "data"
        assert msg.contents[0].screenshot.uri == "data:image/png;base64,abc"

    @pytest.mark.parametrize(
        ("output", "error"),
        [
            ({"type": "text"}, "must contain a computer screenshot"),
            ({"type": "computer_screenshot"}, "missing its image URL or file ID"),
        ],
    )
    async def test_computer_call_output_requires_screenshot(self, output: dict[str, str], error: str) -> None:
        item = cast(OutputItem, {"type": "computer_call_output", "call_id": "call_cc", "output": output})

        with pytest.raises(ValueError, match=error):
            await _output_item_to_message(item)

    async def test_computer_history_preserves_ordered_actions_ids_and_safety_checks(self) -> None:
        actions = [{"type": "click", "x": 1, "y": 2}, {"type": "keypress", "keys": ["ENTER"]}]
        messages = await _output_items_to_messages([
            cast(
                OutputItem,
                {
                    "type": "computer_call",
                    "id": "cc-history",
                    "call_id": "call-history",
                    "actions": actions,
                    "pending_safety_checks": [{"id": "check-1", "code": "untrusted"}],
                    "status": "completed",
                },
            ),
            cast(
                OutputItem,
                {
                    "type": "computer_call_output",
                    "id": "cco-history",
                    "call_id": "call-history",
                    "output": {"type": "computer_screenshot", "file_id": "file-screenshot"},
                    "acknowledged_safety_checks": [{"id": "check-1"}],
                    "status": "completed",
                },
            ),
        ])
        assert [message.role for message in messages] == ["assistant", "tool"]
        call, result = (message.contents[0] for message in messages)
        assert call.type == "computer_tool_call"
        assert call.id == "cc-history"
        assert call.call_id == "call-history"
        assert call.actions == actions
        assert call.pending_safety_checks == [{"id": "check-1", "code": "untrusted"}]
        assert result.type == "computer_tool_result"
        assert result.id == "cco-history"
        assert result.call_id == "call-history"
        assert result.screenshot is not None
        assert result.screenshot.type == "hosted_file"
        assert result.screenshot.file_id == "file-screenshot"
        assert result.acknowledged_safety_checks == [{"id": "check-1"}]

    async def test_custom_tool_call(self) -> None:
        item = cast(
            OutputItem,
            {
                "type": "custom_tool_call",
                "call_id": "call_ct",
                "name": "my_tool",
                "input": '{"key": "value"}',
            },
        )
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_call"
        assert msg.contents[0].name == "my_tool"
        assert msg.contents[0].arguments == '{"key": "value"}'
        assert msg.contents[0].informational_only is True
        assert msg.contents[0].hosted is True

    async def test_custom_tool_call_output(self) -> None:
        item = cast(
            OutputItem,
            {
                "type": "custom_tool_call_output",
                "call_id": "call_ct",
                "output": "result text",
            },
        )
        msg = await _output_item_to_message(item)
        assert msg.role == "tool"
        assert msg.contents[0].type == "function_result"
        assert msg.contents[0].result == "result text"

    async def test_custom_tool_call_output_with_mcp_call_id_routes_to_mcp_server_tool_result(self) -> None:
        """When the host wrote a hosted-MCP result via
        `aoutput_item_custom_tool_call_output`, the persisted call_id keeps
        its `mcp_*` prefix. On read, that result must reconstruct as a
        `mcp_server_tool_result` Content (not `function_result`), so the
        chat-client serialize layer treats it as a hosted-MCP result and
        does not produce an orphan `function_call_output`.
        """
        item = cast(
            OutputItem,
            {
                "type": "custom_tool_call_output",
                "call_id": "mcp_06b686e11f118cf40169f0e5badb3081979842929d5cf04920",
                "output": "found 10 cats",
            },
        )
        msg = await _output_item_to_message(item)
        assert msg.role == "tool"
        assert len(msg.contents) == 1
        c = msg.contents[0]
        assert c.type == "mcp_server_tool_result", (
            f"expected mcp_server_tool_result for mcp_-prefixed call_id; got {c.type}"
        )
        assert c.call_id == "mcp_06b686e11f118cf40169f0e5badb3081979842929d5cf04920"

    async def test_apply_patch_call(self) -> None:
        from azure.ai.agentserver.responses.models import ApplyPatchUpdateFileOperation, OutputItemApplyPatchToolCall

        item = OutputItemApplyPatchToolCall({
            "type": "apply_patch_call",
            "id": "ap-1",
            "call_id": "call_ap",
            "status": "completed",
            "operation": ApplyPatchUpdateFileOperation({
                "type": "update_file",
                "path": "file.py",
                "diff": "+ new line",
            }),
        })
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_call"
        assert msg.contents[0].name == "apply_patch"
        arguments = msg.contents[0].arguments
        assert isinstance(arguments, str)
        assert json.loads(arguments) == {
            "type": "update_file",
            "path": "file.py",
            "diff": "+ new line",
        }
        assert msg.contents[0].informational_only is True
        assert msg.contents[0].hosted is True

    async def test_apply_patch_call_output(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemApplyPatchToolCallOutput

        item = OutputItemApplyPatchToolCallOutput({
            "type": "apply_patch_call_output",
            "id": "apo-1",
            "call_id": "call_ap",
            "status": "completed",
            "output": "patch applied",
        })
        msg = await _output_item_to_message(item)
        assert msg.role == "tool"
        assert msg.contents[0].type == "function_result"
        assert msg.contents[0].result == "patch applied"

    async def test_oauth_consent_request(self) -> None:
        from azure.ai.agentserver.responses.models import OAuthConsentRequestOutputItem

        item = OAuthConsentRequestOutputItem({
            "type": "oauth_consent_request",
            "id": "oauth-1",
            "consent_link": "https://example.com/consent",
            "server_label": "my_server",
        })
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "oauth_consent_request"
        assert msg.contents[0].consent_link == "https://example.com/consent"
        assert msg.contents[0].additional_properties["openai"]["server_label"] == "my_server"
        assert msg.contents[0].additional_properties["server_label"] == "my_server"

    async def test_structured_outputs_dict(self) -> None:
        from azure.ai.agentserver.responses.models import StructuredOutputsOutputItem

        item = StructuredOutputsOutputItem({"type": "structured_outputs", "id": "so-1", "output": {"answer": 42}})
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "text"
        assert json.loads(msg.contents[0].text or "") == {"answer": 42}

    async def test_structured_outputs_string(self) -> None:
        from azure.ai.agentserver.responses.models import StructuredOutputsOutputItem

        item = StructuredOutputsOutputItem({"type": "structured_outputs", "id": "so-2", "output": "plain text"})
        msg = await _output_item_to_message(item)
        assert msg.role == "assistant"
        assert msg.contents[0].text == "plain text"

    async def test_unsupported_type_raises(self) -> None:
        item = cast(OutputItem, {"type": "some_unknown_type"})
        with pytest.raises(ValueError, match="Unsupported OutputItem type: some_unknown_type"):
            await _output_item_to_message(item)


# endregion


# region _item_to_message conversion


class TestItemToMessage:
    """Tests for _item_to_message covering all supported Item types."""

    async def test_message_with_string_content(self) -> None:
        from azure.ai.agentserver.responses.models import ItemMessage

        item = ItemMessage({"type": "message", "role": "user", "content": "hello"})
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "user"
        assert len(msg.contents) == 1
        assert msg.contents[0].type == "text"
        assert msg.contents[0].text == "hello"

    async def test_message_with_input_text_content(self) -> None:
        from azure.ai.agentserver.responses.models import ItemMessage, MessageContentInputTextContent

        item = ItemMessage({
            "type": "message",
            "role": "user",
            "content": [MessageContentInputTextContent({"type": "input_text", "text": "hi there"})],
        })
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "user"
        assert len(msg.contents) == 1
        assert msg.contents[0].text == "hi there"

    async def test_message_with_multiple_contents(self) -> None:
        from azure.ai.agentserver.responses.models import ItemMessage, MessageContentInputTextContent

        item = ItemMessage({
            "type": "message",
            "role": "user",
            "content": [
                MessageContentInputTextContent({"type": "input_text", "text": "first"}),
                MessageContentInputTextContent({"type": "input_text", "text": "second"}),
            ],
        })
        msg = await _item_to_message(item)
        assert msg is not None
        assert len(msg.contents) == 2
        assert msg.contents[0].text == "first"
        assert msg.contents[1].text == "second"

    async def test_output_message(self) -> None:
        from azure.ai.agentserver.responses.models import ItemOutputMessage, OutputMessageContentOutputTextContent

        item = cast(
            ItemOutputMessage,
            {
                "type": "output_message",
                "role": "assistant",
                "content": [cast(OutputMessageContentOutputTextContent, {"type": "output_text", "text": "response"})],
                "status": "completed",
                "id": "msg-1",
            },
        )
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert len(msg.contents) == 1
        assert msg.contents[0].type == "text"
        assert msg.contents[0].text == "response"

    async def test_function_call(self) -> None:
        from azure.ai.agentserver.responses.models import ItemFunctionToolCall

        item = cast(
            ItemFunctionToolCall,
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "get_weather",
                "arguments": '{"city": "NYC"}',
                "status": "completed",
                "id": "fc-1",
            },
        )
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_call"
        assert msg.contents[0].call_id == "call_1"
        assert msg.contents[0].name == "get_weather"
        assert msg.contents[0].arguments == '{"city": "NYC"}'
        assert msg.contents[0].status == "completed"
        assert msg.contents[0].additional_properties["openai"]["item_id"] == "fc-1"
        assert msg.contents[0].additional_properties["fc_id"] == "fc-1"
        assert msg.contents[0].informational_only is False

    async def test_function_call_output(self) -> None:
        from azure.ai.agentserver.responses.models import FunctionCallOutputItemParam

        item = FunctionCallOutputItemParam({"type": "function_call_output", "call_id": "call_1", "output": "sunny"})
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "tool"
        assert msg.contents[0].type == "function_result"
        assert msg.contents[0].call_id == "call_1"
        assert msg.contents[0].result == "sunny"

    @pytest.mark.parametrize("output", [0, False, {"count": 0, "ok": False}])
    async def test_function_call_output_non_string(self, output: Any) -> None:
        from azure.ai.agentserver.responses.models import FunctionCallOutputItemParam

        item = cast(
            FunctionCallOutputItemParam,
            {"type": "function_call_output", "call_id": "call_2", "output": output},
        )
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "tool"
        assert json.loads(msg.contents[0].result) == output

    async def test_function_call_output_without_call_id_raises(self) -> None:
        from azure.ai.agentserver.responses.models import FunctionCallOutputItemParam

        item = FunctionCallOutputItemParam({"type": "function_call_output", "output": "sunny"})
        with pytest.raises(ValueError, match="missing a call_id"):
            await _item_to_message(item)

    async def test_reasoning_with_summary(self) -> None:
        from azure.ai.agentserver.responses.models import ItemReasoningItem, SummaryTextContent

        item = ItemReasoningItem({
            "type": "reasoning",
            "id": "r-1",
            "encrypted_content": "encrypted-reasoning",
            "summary": [SummaryTextContent({"type": "summary_text", "text": "thinking hard"})],
        })
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert len(msg.contents) == 1
        assert msg.contents[0].type == "text_reasoning"
        assert msg.contents[0].id == "r-1"
        assert msg.contents[0].text == "thinking hard"
        assert msg.contents[0].protected_data == "encrypted-reasoning"

    async def test_reasoning_no_summary(self) -> None:
        from azure.ai.agentserver.responses.models import ItemReasoningItem

        item = cast(ItemReasoningItem, {"type": "reasoning", "id": "r-2"})
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert len(msg.contents) == 1
        assert msg.contents[0].type == "text_reasoning"
        assert msg.contents[0].id == "r-2"
        assert msg.contents[0].text is None

    async def test_mcp_call(self) -> None:
        from azure.ai.agentserver.responses.models import ItemMcpToolCall

        item = ItemMcpToolCall({
            "type": "mcp_call",
            "id": "mcp-1",
            "server_label": "my_server",
            "name": "search",
            "arguments": '{"q": "test"}',
        })
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert msg.contents[0].type == "mcp_server_tool_call"
        assert msg.contents[0].server_name == "my_server"
        assert msg.contents[0].tool_name == "search"

    async def test_mcp_call_with_output_reconstructs_mcp_result_content(self) -> None:
        from azure.ai.agentserver.responses.models import ItemMcpToolCall

        item = ItemMcpToolCall({
            "type": "mcp_call",
            "id": "mcp-1",
            "server_label": "my_server",
            "name": "search",
            "arguments": '{"q": "test"}',
            "output": "found 10 cats",
        })
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert len(msg.contents) == 2
        assert msg.contents[0].type == "mcp_server_tool_call"
        assert msg.contents[1].type == "mcp_server_tool_result"
        assert msg.contents[1].output == "found 10 cats"

    async def test_mcp_approval_request(self) -> None:
        from azure.ai.agentserver.responses.models import ItemMcpApprovalRequest

        saved = _make_function_approval_request_content(request_id="apr-1")
        storage = _function_approval_store(saved)

        item = ItemMcpApprovalRequest({
            "type": "mcp_approval_request",
            "id": "apr-1",
            "server_label": "srv",
            "name": "dangerous_tool",
            "arguments": "{}",
        })
        msg = await _item_to_message(item, approval_storage=storage)
        assert msg is not None
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_approval_request"

    async def test_mcp_approval_response(self) -> None:
        from azure.ai.agentserver.responses.models import MCPApprovalResponse

        saved = _make_function_approval_request_content(request_id="apr-1")
        storage = _function_approval_store(saved)

        item = MCPApprovalResponse({
            "type": "mcp_approval_response",
            "approval_request_id": "apr-1",
            "approve": True,
        })
        msg = await _item_to_message(item, approval_storage=storage)
        assert msg is not None
        assert msg.role == "user"
        assert msg.contents[0].type == "function_approval_response"
        assert msg.contents[0].approved is True

    async def test_code_interpreter_call(self) -> None:
        from azure.ai.agentserver.responses.models import ItemCodeInterpreterToolCall

        item = ItemCodeInterpreterToolCall({
            "type": "code_interpreter_call",
            "id": "ci-1",
            "status": "completed",
            "container_id": "c-1",
            "code": "print('hi')",
            "outputs": [],
        })
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert msg.contents[0].type == "code_interpreter_tool_call"

    async def test_image_generation_call(self) -> None:
        from azure.ai.agentserver.responses.models import ItemImageGenToolCall

        item = cast(
            ItemImageGenToolCall,
            {"type": "image_generation_call", "id": "ig-1", "status": "completed"},
        )
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert msg.contents[0].type == "image_generation_tool_call"

    async def test_shell_call(self) -> None:
        from azure.ai.agentserver.responses.models import FunctionShellAction, FunctionShellCallItemParam

        item = cast(
            FunctionShellCallItemParam,
            {
                "type": "shell_call",
                "call_id": "call_sc",
                "action": FunctionShellAction({
                    "commands": ["ls", "-la"],
                    "timeout_ms": 5000,
                    "max_output_length": 1024,
                }),
                "status": "in_progress",
            },
        )
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert msg.contents[0].type == "shell_tool_call"
        assert msg.contents[0].commands == ["ls", "-la"]
        assert msg.contents[0].call_id == "call_sc"
        assert msg.contents[0].timeout_ms == 5000
        assert msg.contents[0].max_output_length == 1024

    async def test_shell_call_output(self) -> None:
        from azure.ai.agentserver.responses.models import (
            FunctionShellCallOutputContentParam,
            FunctionShellCallOutputItemParam,
        )

        output: FunctionShellCallOutputContentParam = {
            "stdout": "file.txt",
            "stderr": "warning",
            "outcome": {"type": "exit", "exit_code": 3},
        }
        item: FunctionShellCallOutputItemParam = {
            "type": "shell_call_output",
            "call_id": "call_sc",
            "output": [output],
            "max_output_length": 1024,
        }
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "tool"
        assert msg.contents[0].type == "shell_tool_result"
        assert msg.contents[0].call_id == "call_sc"
        assert msg.contents[0].outputs is not None
        assert msg.contents[0].outputs[0].stdout == "file.txt"
        assert msg.contents[0].outputs[0].stderr == "warning"
        assert msg.contents[0].outputs[0].exit_code == 3
        assert msg.contents[0].outputs[0].timed_out is False

    async def test_shell_call_output_preserves_timeout(self) -> None:
        from azure.ai.agentserver.responses.models import (
            FunctionShellCallOutputContentParam,
            FunctionShellCallOutputItemParam,
        )

        output: FunctionShellCallOutputContentParam = {
            "stdout": "partial",
            "stderr": "timeout details",
            "outcome": {"type": "timeout"},
        }
        item: FunctionShellCallOutputItemParam = {
            "type": "shell_call_output",
            "call_id": "call_timeout",
            "output": [output],
            "max_output_length": 1024,
        }

        msg = await _item_to_message(item)

        assert msg.contents[0].outputs is not None
        assert msg.contents[0].outputs[0].stdout == "partial"
        assert msg.contents[0].outputs[0].stderr == "timeout details"
        assert msg.contents[0].outputs[0].exit_code is None
        assert msg.contents[0].outputs[0].timed_out is True

    async def test_local_shell_call(self) -> None:
        from azure.ai.agentserver.responses.models import ItemLocalShellToolCall, LocalShellExecAction

        item = ItemLocalShellToolCall({
            "type": "local_shell_call",
            "id": "lsc-1",
            "call_id": "call_lsc",
            "action": LocalShellExecAction({
                "type": "exec",
                "command": ["echo", "hello"],
                "timeout_ms": 5000,
                "env": {},
            }),
            "status": "completed",
        })
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert msg.contents[0].type == "shell_tool_call"
        assert msg.contents[0].commands == ["echo", "hello"]
        assert msg.contents[0].timeout_ms == 5000

    async def test_local_shell_call_output(self) -> None:
        from azure.ai.agentserver.responses.models import ItemLocalShellToolCallOutput

        item = ItemLocalShellToolCallOutput({
            "type": "local_shell_call_output",
            "id": "lsco-1",
            "output": "hello\n",
        })
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "tool"
        assert msg.contents[0].type == "shell_tool_result"

    async def test_file_search_call(self) -> None:
        from azure.ai.agentserver.responses.models import ItemFileSearchToolCall

        item = ItemFileSearchToolCall({
            "type": "file_search_call",
            "id": "fs-1",
            "status": "completed",
            "queries": ["what is AI"],
        })
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_call"
        assert msg.contents[0].name == "file_search"
        assert '"what is AI"' in (msg.contents[0].arguments or "")
        assert msg.contents[0].informational_only is True
        assert msg.contents[0].hosted is True

    async def test_web_search_call(self) -> None:
        from azure.ai.agentserver.responses.models import ItemWebSearchToolCall

        item = cast(
            ItemWebSearchToolCall,
            {
                "type": "web_search_call",
                "id": "ws-1",
                "status": "completed",
            },
        )
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_call"
        assert msg.contents[0].name == "web_search"
        assert msg.contents[0].informational_only is True
        assert msg.contents[0].hosted is True

    async def test_computer_call(self) -> None:
        item = cast(
            Item,
            {
                "type": "computer_call",
                "id": "cc-1",
                "call_id": "call_cc",
                "action": {"type": "click"},
                "pending_safety_checks": [],
                "status": "completed",
            },
        )
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert msg.contents[0].type == "computer_tool_call"
        assert msg.contents[0].id == "cc-1"
        assert msg.contents[0].call_id == "call_cc"
        assert msg.contents[0].actions == [{"type": "click"}]
        assert msg.contents[0].additional_properties["openai"]["computer_action_format"] == "single"
        assert msg.contents[0].additional_properties["computer_action_format"] == "single"
        assert msg.contents[0].user_input_request is True

    async def test_computer_call_output(self) -> None:
        from azure.ai.agentserver.responses.models import ComputerCallOutputItemParam, ComputerScreenshotImage

        item = ComputerCallOutputItemParam({
            "type": "computer_call_output",
            "call_id": "call_cc",
            "output": ComputerScreenshotImage({
                "type": "computer_screenshot",
                "image_url": "data:image/png;base64,abc",
            }),
        })
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "tool"
        assert msg.contents[0].type == "computer_tool_result"
        assert msg.contents[0].call_id == "call_cc"
        assert msg.contents[0].screenshot is not None
        assert msg.contents[0].screenshot.type == "data"
        assert msg.contents[0].screenshot.uri == "data:image/png;base64,abc"

    async def test_computer_call_with_ordered_actions_and_safety_checks(self) -> None:
        actions = [{"type": "move", "x": 1, "y": 2}, {"type": "click", "x": 1, "y": 2}]
        pending_checks = [{"id": "check-1", "code": "untrusted", "message": "Review this page."}]
        item = cast(
            Item,
            {
                "type": "computer_call",
                "id": "cc-plural",
                "call_id": "call-plural",
                "actions": actions,
                "pending_safety_checks": pending_checks,
                "status": "completed",
            },
        )
        msg = await _item_to_message(item)
        call = msg.contents[0]
        assert call.type == "computer_tool_call"
        assert call.actions == actions
        assert call.pending_safety_checks == pending_checks
        assert "computer_action_format" not in call.additional_properties

    async def test_computer_call_output_with_acknowledged_safety_checks(self) -> None:
        item = cast(
            Item,
            {
                "type": "computer_call_output",
                "id": "cco-plural",
                "call_id": "call-plural",
                "output": {"type": "computer_screenshot", "file_id": "file-screenshot"},
                "acknowledged_safety_checks": [{"id": "check-1"}],
                "status": "completed",
            },
        )
        msg = await _item_to_message(item)
        result = msg.contents[0]
        assert result.type == "computer_tool_result"
        assert result.id == "cco-plural"
        assert result.screenshot is not None
        assert result.screenshot.file_id == "file-screenshot"
        assert result.acknowledged_safety_checks == [{"id": "check-1"}]

    async def test_custom_tool_call(self) -> None:
        from azure.ai.agentserver.responses.models import ItemCustomToolCall

        item = ItemCustomToolCall({
            "type": "custom_tool_call",
            "call_id": "call_ct",
            "name": "my_tool",
            "input": '{"key": "value"}',
        })
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_call"
        assert msg.contents[0].name == "my_tool"
        assert msg.contents[0].arguments == '{"key": "value"}'
        assert msg.contents[0].informational_only is True
        assert msg.contents[0].hosted is True

    async def test_custom_tool_call_output(self) -> None:
        from azure.ai.agentserver.responses.models import ItemCustomToolCallOutput

        item = cast(
            ItemCustomToolCallOutput,
            {
                "type": "custom_tool_call_output",
                "call_id": "call_ct",
                "output": "result text",
            },
        )
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "tool"
        assert msg.contents[0].type == "function_result"
        assert msg.contents[0].result == "result text"

    async def test_custom_tool_call_output_non_string(self) -> None:
        from azure.ai.agentserver.responses.models import ItemCustomToolCallOutput

        item = cast(
            ItemCustomToolCallOutput,
            {
                "type": "custom_tool_call_output",
                "call_id": "call_ct2",
                "output": 123,
            },
        )
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.contents[0].result == "123"

    async def test_custom_tool_call_output_with_mcp_call_id_routes_to_mcp_server_tool_result(self) -> None:
        """Issue #5546: input items carrying a hosted-MCP result (from a
        prior turn that the framework wrote via
        `aoutput_item_custom_tool_call_output`) must reconstruct as a
        `mcp_server_tool_result` Content, not `function_result`. Otherwise
        the chat-client serialize layer turns it into an orphan
        `function_call_output` with `mcp_*` call_id and the Responses API
        rejects the next turn.
        """
        from azure.ai.agentserver.responses.models import ItemCustomToolCallOutput

        item = ItemCustomToolCallOutput({
            "type": "custom_tool_call_output",
            "call_id": "mcp_06b686e11f118cf40169f0e5badb3081979842929d5cf04920",
            "output": "found 10 cats",
        })
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "tool"
        assert len(msg.contents) == 1
        c = msg.contents[0]
        assert c.type == "mcp_server_tool_result", (
            f"expected mcp_server_tool_result for mcp_-prefixed call_id; got {c.type}"
        )
        assert c.call_id == "mcp_06b686e11f118cf40169f0e5badb3081979842929d5cf04920"

    async def test_apply_patch_call(self) -> None:
        from azure.ai.agentserver.responses.models import ApplyPatchToolCallItemParam, ApplyPatchUpdateFileOperation

        item = cast(
            ApplyPatchToolCallItemParam,
            {
                "type": "apply_patch_call",
                "call_id": "call_ap",
                "operation": ApplyPatchUpdateFileOperation({
                    "type": "update_file",
                    "path": "file.py",
                    "diff": "+ new line",
                }),
            },
        )
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_call"
        assert msg.contents[0].name == "apply_patch"
        arguments = msg.contents[0].arguments
        assert isinstance(arguments, str)
        assert json.loads(arguments) == {
            "type": "update_file",
            "path": "file.py",
            "diff": "+ new line",
        }
        assert msg.contents[0].informational_only is True
        assert msg.contents[0].hosted is True

    async def test_apply_patch_call_output(self) -> None:
        from azure.ai.agentserver.responses.models import ApplyPatchToolCallOutputItemParam

        item = cast(
            ApplyPatchToolCallOutputItemParam,
            {
                "type": "apply_patch_call_output",
                "call_id": "call_ap",
                "output": "patch applied",
            },
        )
        msg = await _item_to_message(item)
        assert msg is not None
        assert msg.role == "tool"
        assert msg.contents[0].type == "function_result"
        assert msg.contents[0].result == "patch applied"

    async def test_unsupported_type_raises(self) -> None:
        item = cast(Item, {"type": "some_unknown_type"})
        with pytest.raises(ValueError, match="Unsupported Item type: some_unknown_type"):
            await _item_to_message(item)


# endregion


# region Multi-turn with mixed content


async def _post_json(
    server: ResponsesHostServer,
    payload: dict[str, Any],
) -> httpx.Response:
    """Send a POST /responses request with a raw JSON payload."""
    transport = httpx.ASGITransport(app=server)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/responses", json=payload)


def _make_multi_response_agent(
    responses: list[AgentResponse],
    stream_updates_list: list[list[AgentResponseUpdate]] | None = None,
) -> MagicMock:
    """Create a mock agent that returns different responses on successive calls."""
    agent = _RawAgentMock()
    agent.id = "test-agent"
    agent.name = "Test Agent"
    agent.description = "A mock agent for testing"
    agent.context_providers = []
    agent.default_options = {}
    agent.client = MagicMock()
    agent.client.STORES_BY_DEFAULT = False

    def create_session(*, session_id: str | None = None) -> AgentSession:
        return AgentSession(session_id=session_id)

    agent.create_session = MagicMock(side_effect=create_session)

    call_index = [0]

    async def _stream_gen(updates: list[AgentResponseUpdate]) -> AsyncIterator[AgentResponseUpdate]:
        for update in updates:
            yield update

    async def _response_gen(response: AgentResponse) -> AsyncIterator[AgentResponseUpdate]:
        for message in response.messages:
            yield AgentResponseUpdate(contents=message.contents, role=message.role)

    def run_dispatch(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
        del args, kwargs
        idx = call_index[0]
        call_index[0] += 1
        updates = stream_updates_list[idx] if stream_updates_list is not None else None
        return ResponseStream(
            _stream_gen(updates) if updates is not None else _response_gen(responses[idx]),
            finalizer=AgentResponse.from_updates,
        )

    agent.run = MagicMock(side_effect=run_dispatch)

    return agent


@pytest.mark.xdist_group("session_isolation")
class TestMultiTurnMixedContent:
    """End-to-end multi-turn tests with mixed text and non-text content types."""

    async def test_text_and_image_input_single_turn(self) -> None:
        """Agent receives a message with text and image content via URL."""
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("I see a cat!")])])
        )
        server = _make_server(agent)

        resp = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Describe this animal"},
                            {"type": "input_image", "image_url": "https://example.com/cat.jpg"},
                        ],
                    }
                ],
                "stream": False,
            },
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

        # Verify agent received text + image
        messages = agent.run.call_args.kwargs["messages"]
        assert len(messages) == 1
        assert messages[0].role == "user"
        assert len(messages[0].contents) == 2
        assert messages[0].contents[0].type == "text"
        assert messages[0].contents[0].text == "Describe this animal"
        assert messages[0].contents[1].type == "uri"
        assert messages[0].contents[1].uri == "https://example.com/cat.jpg"

    async def test_text_and_file_input_single_turn(self) -> None:
        """Agent receives a message with text and file content via URL."""
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("File received")])])
        )
        server = _make_server(agent)

        resp = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Summarize this document"},
                            {"type": "input_file", "file_url": "https://example.com/doc.pdf", "filename": "doc.pdf"},
                        ],
                    }
                ],
                "stream": False,
            },
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

        messages = agent.run.call_args.kwargs["messages"]
        assert len(messages) == 1
        assert len(messages[0].contents) == 2
        assert messages[0].contents[0].type == "text"
        assert messages[0].contents[0].text == "Summarize this document"
        assert messages[0].contents[1].type == "uri"
        assert messages[0].contents[1].uri == "https://example.com/doc.pdf"

    async def test_text_and_file_data_input_single_turn(self) -> None:
        """Agent receives a message with text and file content via inline file_data."""
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("File received")])])
        )
        server = _make_server(agent)

        resp = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Summarize this document"},
                            {
                                "type": "input_file",
                                "file_data": "data:application/pdf;base64,JVBERi0xLjQ=",
                                "filename": "doc.pdf",
                            },
                        ],
                    }
                ],
                "stream": False,
            },
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

        messages = agent.run.call_args.kwargs["messages"]
        assert len(messages) == 1
        assert len(messages[0].contents) == 2
        assert messages[0].contents[0].type == "text"
        assert messages[0].contents[0].text == "Summarize this document"
        assert messages[0].contents[1].type == "data"
        assert messages[0].contents[1].uri == "data:application/pdf;base64,JVBERi0xLjQ="

    async def test_text_mime_file_data_decoded(self) -> None:
        """Agent receives a text/* file_data that is base64-decoded to plain text."""
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Got it")])])
        )
        server = _make_server(agent)

        import base64

        encoded = base64.b64encode(b"Hello, world!").decode()

        resp = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_file",
                                "file_data": f"data:text/plain;base64,{encoded}",
                                "filename": "greeting.txt",
                            },
                        ],
                    }
                ],
                "stream": False,
            },
        )

        assert resp.status_code == 200

        messages = agent.run.call_args.kwargs["messages"]
        assert len(messages) == 1
        assert messages[0].contents[0].type == "text"
        assert messages[0].contents[0].text == "[File: greeting.txt]\nHello, world!"

    async def test_text_mime_file_data_invalid_base64_falls_through(self) -> None:
        """Invalid base64 in a text/* file_data falls through to URI passthrough."""
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Got it")])])
        )
        server = _make_server(agent)

        resp = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_file",
                                "file_data": "data:text/plain;base64,!!!invalid!!!",
                                "filename": "bad.txt",
                            },
                        ],
                    }
                ],
                "stream": False,
            },
        )

        assert resp.status_code == 200

        messages = agent.run.call_args.kwargs["messages"]
        assert len(messages) == 1
        assert messages[0].contents[0].type == "data"
        assert messages[0].contents[0].uri == "data:text/plain;base64,!!!invalid!!!"

    async def test_mixed_text_and_image_input(self) -> None:
        """Agent receives a single message with both text and image content."""
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Got it!")])])
        )
        server = _make_server(agent)

        resp = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "What's in this image?"},
                            {"type": "input_image", "image_url": "https://example.com/photo.jpg"},
                        ],
                    }
                ],
                "stream": False,
            },
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

        messages = agent.run.call_args.kwargs["messages"]
        assert len(messages) == 1
        assert len(messages[0].contents) == 2
        assert messages[0].contents[0].type == "text"
        assert messages[0].contents[0].text == "What's in this image?"
        assert messages[0].contents[1].type == "uri"
        assert messages[0].contents[1].uri == "https://example.com/photo.jpg"

    async def test_function_call_items_in_input(self) -> None:
        """Input contains function_call and function_call_output items."""
        agent = _make_agent(
            response=AgentResponse(
                messages=[Message(role="assistant", contents=[Content.from_text("Weather is sunny!")])]
            )
        )
        server = _make_server(agent)

        resp = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {"type": "message", "role": "user", "content": "What's the weather?"},
                    {
                        "type": "function_call",
                        "id": "fc-1",
                        "call_id": "call_1",
                        "name": "get_weather",
                        "arguments": '{"city": "NYC"}',
                        "status": "completed",
                    },
                    {"type": "function_call_output", "call_id": "call_1", "output": "sunny, 72F"},
                ],
                "stream": False,
            },
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

        messages = agent.run.call_args.kwargs["messages"]
        assert len(messages) == 3
        assert messages[0].role == "user"
        assert messages[0].contents[0].type == "text"
        assert messages[1].role == "assistant"
        assert messages[1].contents[0].type == "function_call"
        assert messages[1].contents[0].name == "get_weather"
        assert messages[2].role == "tool"
        assert messages[2].contents[0].type == "function_result"
        assert messages[2].contents[0].result == "sunny, 72F"

    async def test_multi_turn_text_then_text_with_image(self) -> None:
        """First turn sends text, second turn sends text + image with previous_response_id."""
        agent = _make_multi_response_agent([
            AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Send me an image")])]),
            AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Nice cat!")])]),
        ])
        server = _make_server(agent)

        # Turn 1: simple text
        resp1 = await _post(server, input_text="Hello", stream=False)
        assert resp1.status_code == 200
        response_id = resp1.json()["id"]

        # Turn 2: text + image input referencing turn 1
        resp2 = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Here is my cat photo"},
                            {"type": "input_image", "image_url": "https://example.com/cat.jpg"},
                        ],
                    }
                ],
                "stream": False,
                "previous_response_id": response_id,
            },
        )

        assert resp2.status_code == 200
        body2 = resp2.json()
        assert body2["status"] == "completed"

        # Verify second call receives history from turn 1 + text+image input
        second_call_messages = agent.run.call_args_list[1].kwargs["messages"]
        # History: output message from turn 1 ("Send me an image")
        # Input: message with text + image
        assert len(second_call_messages) >= 2
        # Last message should be the text+image input
        last_msg = second_call_messages[-1]
        assert last_msg.role == "user"
        assert len(last_msg.contents) == 2
        assert last_msg.contents[0].type == "text"
        assert last_msg.contents[0].text == "Here is my cat photo"
        assert last_msg.contents[1].type == "uri"
        assert last_msg.contents[1].uri == "https://example.com/cat.jpg"
        # History should include the assistant response from turn 1
        history_msgs = second_call_messages[:-1]
        assistant_texts = [
            c.text for m in history_msgs if m.role == "assistant" for c in m.contents if c.type == "text"
        ]
        assert "Send me an image" in assistant_texts

    async def test_multi_turn_function_call_in_history(self) -> None:
        """Turn 1 produces function call + result, turn 2 sees them in history."""
        agent = _make_multi_response_agent([
            AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[Content.from_function_call("call_1", "search", arguments='{"q": "cats"}')],
                    ),
                    Message(role="tool", contents=[Content.from_function_result("call_1", result="found 10 cats")]),
                    Message(role="assistant", contents=[Content.from_text("I found 10 cats!")]),
                ]
            ),
            AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Here are more details")])]),
        ])
        server = _make_server(agent)

        # Turn 1
        resp1 = await _post(server, input_text="Search for cats", stream=False)
        assert resp1.status_code == 200
        response_id = resp1.json()["id"]

        # Verify turn 1 output has function_call, function_call_output, and message
        types1 = [item["type"] for item in resp1.json()["output"]]
        assert "function_call" in types1
        assert "function_call_output" in types1
        assert "message" in types1

        # Turn 2
        resp2 = await _post_json(
            server,
            {
                "model": "test-model",
                "input": "Tell me more",
                "stream": False,
                "previous_response_id": response_id,
            },
        )
        assert resp2.status_code == 200
        assert resp2.json()["status"] == "completed"

        # Verify turn 2 received history including function call/result
        second_call_messages = agent.run.call_args_list[1].kwargs["messages"]
        roles = [m.role for m in second_call_messages]
        assert "assistant" in roles
        assert "tool" in roles
        # The function call should be in the history
        fc_contents = [
            c for m in second_call_messages if m.role == "assistant" for c in m.contents if c.type == "function_call"
        ]
        assert len(fc_contents) >= 1
        assert fc_contents[0].name == "search"

    async def test_hosted_mcp_call_round_trip_does_not_orphan_function_call_output(self) -> None:
        """Turn 1 produces hosted MCP call + result, turn 2 must replay both without orphaning output."""
        agent = _make_multi_response_agent([
            AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_mcp_server_tool_call(
                                call_id="mcp_abc123",
                                tool_name="search",
                                server_name="api_specs",
                                arguments='{"q": "cats"}',
                            )
                        ],
                    ),
                    Message(
                        role="tool",
                        contents=[
                            Content.from_mcp_server_tool_result(
                                call_id="mcp_abc123",
                                output=[Content.from_text(text="found 10 cats")],
                            )
                        ],
                    ),
                    Message(role="assistant", contents=[Content.from_text("I found 10 cats!")]),
                ]
            ),
            AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Here are more details")])]),
        ])
        server = _make_server(agent)

        resp1 = await _post(server, input_text="Search for cats", stream=False)
        assert resp1.status_code == 200
        response_id = resp1.json()["id"]

        types1 = [item["type"] for item in resp1.json()["output"]]
        assert "mcp_call" in types1
        assert "custom_tool_call_output" not in types1

        resp2 = await _post_json(
            server,
            {
                "model": "test-model",
                "input": "Tell me more",
                "stream": False,
                "previous_response_id": response_id,
            },
        )
        assert resp2.status_code == 200
        assert resp2.json()["status"] == "completed"

        second_call_messages = agent.run.call_args_list[1].kwargs["messages"]
        mcp_call_contents = [c for m in second_call_messages for c in m.contents if c.type == "mcp_server_tool_call"]
        mcp_result_contents = [
            c for m in second_call_messages for c in m.contents if c.type == "mcp_server_tool_result"
        ]
        function_result_contents = [c for m in second_call_messages for c in m.contents if c.type == "function_result"]

        assert len(mcp_call_contents) >= 1
        assert len(mcp_result_contents) >= 1
        assert all((c.call_id or "") != "mcp_abc123" for c in function_result_contents)
        assert any((c.call_id or "") == "mcp_abc123" for c in mcp_call_contents)
        assert any((c.call_id or "") == "mcp_abc123" for c in mcp_result_contents)

    async def test_multi_turn_reasoning_in_history(self) -> None:
        """Turn 1 produces reasoning + text, turn 2 sees them in history."""
        agent = _make_multi_response_agent([
            AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_text_reasoning(text="Let me think about this..."),
                            Content.from_text("The answer is 42"),
                        ],
                    ),
                ]
            ),
            AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Indeed, it is 42")])]),
        ])
        server = _make_server(agent)

        # Turn 1
        resp1 = await _post(server, input_text="What is the answer?", stream=False)
        assert resp1.status_code == 200
        response_id = resp1.json()["id"]
        types1 = [item["type"] for item in resp1.json()["output"]]
        assert "reasoning" in types1
        assert "message" in types1

        # Turn 2
        resp2 = await _post_json(
            server,
            {
                "model": "test-model",
                "input": "Are you sure?",
                "stream": False,
                "previous_response_id": response_id,
            },
        )
        assert resp2.status_code == 200
        assert resp2.json()["status"] == "completed"

        # Verify history includes the reasoning and text from turn 1
        second_call_messages = agent.run.call_args_list[1].kwargs["messages"]
        assert len(second_call_messages) >= 2  # history + new input

    async def test_multi_turn_with_mixed_content_and_streaming(self) -> None:
        """Turn 1 non-streaming, turn 2 streaming with image input."""
        turn2_updates = [
            AgentResponseUpdate(contents=[Content.from_text("I see ")], role="assistant"),
            AgentResponseUpdate(contents=[Content.from_text("a cat!")], role="assistant"),
        ]

        agent = _make_multi_response_agent(
            responses=[
                AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Send me an image")])]),
                AgentResponse(messages=[]),  # placeholder, not used for streaming
            ],
            stream_updates_list=[
                [],  # placeholder for turn 1 (non-streaming)
                turn2_updates,
            ],
        )
        server = _make_server(agent)

        # Turn 1: non-streaming text
        resp1 = await _post(server, input_text="Hello", stream=False)
        assert resp1.status_code == 200
        response_id = resp1.json()["id"]

        # Turn 2: streaming with image input
        resp2 = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Describe this:"},
                            {"type": "input_image", "image_url": "https://example.com/cat.jpg"},
                        ],
                    }
                ],
                "stream": True,
                "previous_response_id": response_id,
            },
        )

        assert resp2.status_code == 200
        assert "text/event-stream" in resp2.headers["content-type"]

        events = _parse_sse_events(resp2.text)
        types = _sse_event_types(events)
        assert types[0] == "response.created"
        assert types[-1] == "response.completed"
        assert "response.output_text.delta" in types

        # Verify accumulated text
        text_done = [e for e in events if e["event"] == "response.output_text.done"]
        assert len(text_done) == 1
        assert text_done[0]["data"]["text"] == "I see a cat!"

    async def test_text_with_mcp_call_items(self) -> None:
        """Input contains text message + mcp_call item and the agent processes it."""
        agent = _make_agent(
            response=AgentResponse(
                messages=[Message(role="assistant", contents=[Content.from_text("MCP result received")])]
            )
        )
        server = _make_server(agent)

        resp = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {"type": "message", "role": "user", "content": "Search using MCP"},
                    {
                        "type": "mcp_call",
                        "id": "mcp-1",
                        "server_label": "my_server",
                        "name": "search",
                        "arguments": '{"query": "test"}',
                    },
                ],
                "stream": False,
            },
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

        messages = agent.run.call_args.kwargs["messages"]
        assert len(messages) == 2
        assert messages[0].role == "user"
        assert messages[0].contents[0].type == "text"
        assert messages[0].contents[0].text == "Search using MCP"
        assert messages[1].role == "assistant"
        assert messages[1].contents[0].type == "mcp_server_tool_call"
        assert messages[1].contents[0].server_name == "my_server"
        assert messages[1].contents[0].tool_name == "search"

    async def test_three_turn_conversation_with_mixed_content(self) -> None:
        """Three-turn conversation: text → function call → image input."""
        agent = _make_multi_response_agent([
            AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Hello! How can I help?")])]),
            AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[Content.from_function_call("call_1", "analyze", arguments='{"mode": "deep"}')],
                    ),
                    Message(role="tool", contents=[Content.from_function_result("call_1", result="analysis complete")]),
                    Message(role="assistant", contents=[Content.from_text("Analysis done!")]),
                ]
            ),
            AgentResponse(
                messages=[Message(role="assistant", contents=[Content.from_text("The image shows a chart")])]
            ),
        ])
        server = _make_server(agent)

        # Turn 1: text
        resp1 = await _post(server, input_text="Hi", stream=False)
        assert resp1.status_code == 200
        id1 = resp1.json()["id"]

        # Turn 2: text, referencing turn 1
        resp2 = await _post_json(
            server,
            {
                "model": "test-model",
                "input": "Analyze something",
                "stream": False,
                "previous_response_id": id1,
            },
        )
        assert resp2.status_code == 200
        id2 = resp2.json()["id"]

        # Turn 3: image input, referencing turn 2
        resp3 = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "What about this image?"},
                            {"type": "input_image", "image_url": "https://example.com/chart.png"},
                        ],
                    }
                ],
                "stream": False,
                "previous_response_id": id2,
            },
        )

        assert resp3.status_code == 200
        assert resp3.json()["status"] == "completed"

        # Verify turn 3 received full history from turns 1+2 plus new image input
        third_call_messages = agent.run.call_args_list[2].kwargs["messages"]
        # Should have: history from turn 1 (assistant text) + history from turn 2
        # (function_call, function_call_output, text) + new input (text + image)
        assert len(third_call_messages) >= 5

        # Last message should contain the image
        last_msg = third_call_messages[-1]
        assert last_msg.role == "user"
        image_contents = [c for c in last_msg.contents if c.type == "uri"]
        assert len(image_contents) == 1
        assert image_contents[0].uri == "https://example.com/chart.png"

        # History should include function call from turn 2
        fc_contents = [
            c
            for m in third_call_messages[:-1]
            if m.role == "assistant"
            for c in m.contents
            if c.type == "function_call"
        ]
        assert any(c.name == "analyze" for c in fc_contents)

    async def test_input_with_hosted_file_image(self) -> None:
        """Input contains an image referenced by file_id (hosted file)."""
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Image analyzed")])])
        )
        server = _make_server(agent)

        resp = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Analyze this image"},
                            {"type": "input_image", "file_id": "file-abc123"},
                        ],
                    }
                ],
                "stream": False,
            },
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

        messages = agent.run.call_args.kwargs["messages"]
        assert len(messages) == 1
        assert len(messages[0].contents) == 2
        assert messages[0].contents[0].type == "text"
        assert messages[0].contents[0].text == "Analyze this image"
        assert messages[0].contents[1].type == "hosted_file"
        assert messages[0].contents[1].file_id == "file-abc123"

    async def test_multi_turn_text_and_image_then_text_and_file(self) -> None:
        """Turn 1 sends text+image, turn 2 sends text+file, both in history."""
        agent = _make_multi_response_agent([
            AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("I see a landscape")])]),
            AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Document summarized")])]),
        ])
        server = _make_server(agent)

        # Turn 1: text + image
        resp1 = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "What is in this photo?"},
                            {"type": "input_image", "image_url": "https://example.com/landscape.jpg"},
                        ],
                    }
                ],
                "stream": False,
            },
        )
        assert resp1.status_code == 200
        id1 = resp1.json()["id"]

        # Turn 2: text + file, referencing turn 1
        resp2 = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Now summarize this report"},
                            {
                                "type": "input_file",
                                "file_url": "https://example.com/report.pdf",
                                "filename": "report.pdf",
                            },
                        ],
                    }
                ],
                "stream": False,
                "previous_response_id": id1,
            },
        )
        assert resp2.status_code == 200
        assert resp2.json()["status"] == "completed"

        # Verify turn 2 received history from turn 1 + new text+file input
        second_call_messages = agent.run.call_args_list[1].kwargs["messages"]
        assert len(second_call_messages) >= 2

        # History should include the assistant response from turn 1
        assistant_texts = [
            c.text for m in second_call_messages if m.role == "assistant" for c in m.contents if c.type == "text"
        ]
        assert "I see a landscape" in assistant_texts

        # Last message should be text + file
        last_msg = second_call_messages[-1]
        assert last_msg.role == "user"
        assert len(last_msg.contents) == 2
        assert last_msg.contents[0].type == "text"
        assert last_msg.contents[0].text == "Now summarize this report"
        assert last_msg.contents[1].type == "uri"
        assert last_msg.contents[1].uri == "https://example.com/report.pdf"

    async def test_multi_turn_function_call_then_text_and_image(self) -> None:
        """Turn 1: text + function call + result, turn 2: text + image."""
        agent = _make_multi_response_agent([
            AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[Content.from_function_call("call_1", "get_info", arguments='{"id": 1}')],
                    ),
                    Message(role="tool", contents=[Content.from_function_result("call_1", result="info data")]),
                    Message(role="assistant", contents=[Content.from_text("Here is the info")]),
                ]
            ),
            AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("Image matches the data")])]),
        ])
        server = _make_server(agent)

        # Turn 1: text triggers function call
        resp1 = await _post(server, input_text="Get info for item 1", stream=False)
        assert resp1.status_code == 200
        id1 = resp1.json()["id"]

        types1 = [item["type"] for item in resp1.json()["output"]]
        assert "function_call" in types1
        assert "function_call_output" in types1
        assert "message" in types1

        # Turn 2: text + image referencing turn 1
        resp2 = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Does this image match?"},
                            {"type": "input_image", "image_url": "https://example.com/item1.jpg"},
                        ],
                    }
                ],
                "stream": False,
                "previous_response_id": id1,
            },
        )
        assert resp2.status_code == 200
        assert resp2.json()["status"] == "completed"

        # Verify turn 2 received history with function call + new text+image
        second_call_messages = agent.run.call_args_list[1].kwargs["messages"]
        # History should contain function_call and function_result from turn 1
        fc_contents = [
            c for m in second_call_messages if m.role == "assistant" for c in m.contents if c.type == "function_call"
        ]
        assert any(c.name == "get_info" for c in fc_contents)
        tool_contents = [
            c for m in second_call_messages if m.role == "tool" for c in m.contents if c.type == "function_result"
        ]
        assert any(c.result == "info data" for c in tool_contents)

        # Last message should be text + image
        last_msg = second_call_messages[-1]
        assert last_msg.role == "user"
        assert len(last_msg.contents) == 2
        assert last_msg.contents[0].type == "text"
        assert last_msg.contents[0].text == "Does this image match?"
        assert last_msg.contents[1].type == "uri"
        assert last_msg.contents[1].uri == "https://example.com/item1.jpg"


# endregion


# region Function approval round-trip


class TestFunctionApprovalConversion:
    """Tests for the approval-aware paths in `_item_to_message` / `_output_item_to_message`."""

    async def test_output_item_mcp_approval_request_loads_from_storage(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemMcpApprovalRequest

        saved = _make_function_approval_request_content(request_id="apr-1")
        storage = _function_approval_store(saved)

        item = OutputItemMcpApprovalRequest({
            "type": "mcp_approval_request",
            "id": "apr-1",
            "server_label": "srv",
            "name": "dangerous_tool",
            "arguments": "{}",
        })
        msg = await _output_item_to_message(item, approval_storage=storage)
        assert msg.role == "assistant"
        c = msg.contents[0]
        assert c.type == "function_approval_request"
        assert c.id == "apr-1"
        # The full saved Content (incl. function_call) is restored.
        function_call = c.function_call
        assert function_call is not None
        assert function_call.name == "delete_file"

    async def test_output_item_mcp_approval_request_without_storage_raises(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemMcpApprovalRequest

        item = OutputItemMcpApprovalRequest({
            "type": "mcp_approval_request",
            "id": "apr-1",
            "server_label": "srv",
            "name": "dangerous_tool",
            "arguments": "{}",
        })
        with pytest.raises(ValueError, match="ApprovalStorage is required"):
            await _output_item_to_message(item)

    async def test_output_item_mcp_approval_response_resolves_to_approval_response(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemMcpApprovalResponseResource

        saved = _make_function_approval_request_content(request_id="apr-1")
        storage = _function_approval_store(saved)

        item = OutputItemMcpApprovalResponseResource({
            "type": "mcp_approval_response",
            "id": "resp-1",
            "approval_request_id": "apr-1",
            "approve": True,
        })
        msg = await _output_item_to_message(item, approval_storage=storage)
        assert msg.role == "user"
        c = msg.contents[0]
        assert c.type == "function_approval_response"
        assert c.approved is True
        assert c.id == "apr-1"
        function_call = c.function_call
        assert function_call is not None
        assert function_call.name == "delete_file"

    async def test_output_item_mcp_approval_response_without_storage_raises(self) -> None:
        from azure.ai.agentserver.responses.models import OutputItemMcpApprovalResponseResource

        item = OutputItemMcpApprovalResponseResource({
            "type": "mcp_approval_response",
            "id": "resp-1",
            "approval_request_id": "apr-1",
            "approve": False,
        })
        with pytest.raises(ValueError, match="ApprovalStorage is required"):
            await _output_item_to_message(item)

    async def test_input_item_mcp_approval_request_loads_from_storage(self) -> None:
        from azure.ai.agentserver.responses.models import ItemMcpApprovalRequest

        saved = _make_function_approval_request_content(request_id="apr-1")
        storage = _function_approval_store(saved)

        item = ItemMcpApprovalRequest({
            "type": "mcp_approval_request",
            "id": "apr-1",
            "server_label": "srv",
            "name": "dangerous_tool",
            "arguments": "{}",
        })
        msg = await _item_to_message(item, approval_storage=storage)
        assert msg.role == "assistant"
        assert msg.contents[0].type == "function_approval_request"
        assert msg.contents[0].id == "apr-1"

    async def test_input_item_mcp_approval_response_resolves_to_approval_response(self) -> None:
        from azure.ai.agentserver.responses.models import MCPApprovalResponse

        saved = _make_function_approval_request_content(request_id="apr-1")
        storage = _function_approval_store(saved)

        item = MCPApprovalResponse({
            "type": "mcp_approval_response",
            "approval_request_id": "apr-1",
            "approve": False,
        })
        msg = await _item_to_message(item, approval_storage=storage)
        assert msg.role == "user"
        c = msg.contents[0]
        assert c.type == "function_approval_response"
        assert c.approved is False


@pytest.mark.xdist_group("session_isolation")
class TestFunctionApprovalRoundTrip:
    """End-to-end round-trip tests for the function approval flow.

    Turn 1: the agent emits a `function_approval_request` content; the
        server emits an `mcp_approval_request` output item and persists
        the original Content under the emitted id in approval storage.
    Turn 2: the caller sends an `mcp_approval_response` input item back;
        the server resolves it (via approval storage) into a
        `function_approval_response` content delivered to the agent.
    """

    async def test_non_streaming_emits_mcp_approval_request_and_persists_to_storage(self) -> None:
        request_content = _make_function_approval_request_content()
        agent = _make_agent(response=AgentResponse(messages=[Message(role="assistant", contents=[request_content])]))
        server = _make_server(agent)

        resp = await _post(server, stream=False)

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"
        approval_items = [item for item in body["output"] if item["type"] == "mcp_approval_request"]
        assert len(approval_items) == 1
        approval_request_id = approval_items[0]["id"]
        assert approval_items[0]["name"] == "delete_file"
        assert approval_items[0]["server_label"] == "my_server"

        # Storage must contain a saved entry under the emitted request id.
        loaded = await server._function_approval_storage_provider.get_store(  # pyright: ignore[reportPrivateUsage]
            config=server.config, platform_context=get_request_context()
        ).load_approval_request(approval_request_id)
        assert loaded.type == "function_approval_request"
        assert loaded.function_call is not None
        assert loaded.function_call.name == "delete_file"

    @pytest.mark.parametrize("with_preamble", [False, True])
    async def test_streaming_emits_mcp_approval_request_and_persists_to_storage(self, with_preamble: bool) -> None:
        request_content = _make_function_approval_request_content(request_id="apr_streaming")
        updates: list[AgentResponseUpdate] = []
        preambles = ("Checking the refund policy.", "The refund requires approval.")
        if with_preamble:
            client = OpenAIChatClient(model="test-model", api_key="test-key")
            for output_index, text in enumerate(preambles):
                event_args: dict[str, Any] = {
                    "content_index": 0,
                    "item_id": f"message_{output_index}",
                    "output_index": output_index,
                    "sequence_number": output_index * 2,
                }
                for event in (
                    ResponseTextDeltaEvent(type="response.output_text.delta", delta=text, logprobs=[], **event_args),
                    ResponseTextDoneEvent(type="response.output_text.done", text=text, logprobs=[], **event_args),
                ):
                    update = client._parse_chunk_from_openai(event, {}, {})
                    updates.append(
                        AgentResponseUpdate(
                            contents=update.contents,
                            message_id=update.message_id,
                            role="assistant",
                        )
                    )
        updates.append(AgentResponseUpdate(contents=[request_content], role="assistant"))
        agent = _make_agent(stream_updates=updates)
        server = _make_server(agent)

        resp = await _post(server, stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)
        assert types[0] == "response.created"
        assert types[-1] == "response.completed"

        if with_preamble:
            assert [event["data"]["text"] for event in events if event["event"] == "response.output_text.done"] == list(
                preambles
            )

        approval_request_id: str | None = None
        for e in events:
            if e["event"] != "response.output_item.added":
                continue
            item: dict[str, Any] = e["data"].get("item") or {}
            if item.get("type") == "mcp_approval_request":
                approval_request_id = item.get("id")
                break
        assert approval_request_id is not None

        loaded = await server._function_approval_storage_provider.get_store(  # pyright: ignore[reportPrivateUsage]
            config=server.config, platform_context=get_request_context()
        ).load_approval_request(approval_request_id)
        assert loaded.type == "function_approval_request"

    async def test_round_trip_approval_response_reaches_agent(self) -> None:
        """Two-turn: turn 1 emits an approval request; turn 2 sends an
        approval response and the agent receives a `function_approval_response`."""
        request_content = _make_function_approval_request_content()

        agent = _make_multi_response_agent(
            responses=[
                AgentResponse(messages=[Message(role="assistant", contents=[request_content])]),
                AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("done")])]),
            ]
        )
        server = _make_server(agent)

        first = await _post(server, stream=False)
        assert first.status_code == 200
        first_body = first.json()
        approval_items = [item for item in first_body["output"] if item["type"] == "mcp_approval_request"]
        assert len(approval_items) == 1
        approval_request_id = approval_items[0]["id"]

        # Send back an approval response that references the saved request id.
        second_payload: dict[str, Any] = {
            "model": "test-model",
            "input": [
                {
                    "type": "mcp_approval_response",
                    "approval_request_id": approval_request_id,
                    "approve": True,
                }
            ],
            "stream": False,
        }
        second = await _post_json(server, second_payload)
        assert second.status_code == 200

        # The agent's second invocation must have received a
        # function_approval_response content carrying the original function_call.
        assert agent.run.call_count == 2
        second_call_kwargs = agent.run.call_args_list[1].kwargs
        approval_responses = [
            c for m in second_call_kwargs["messages"] for c in m.contents if c.type == "function_approval_response"
        ]
        assert len(approval_responses) == 1
        assert approval_responses[0].approved is True
        assert approval_responses[0].function_call.name == "delete_file"

    async def test_round_trip_approval_response_rejected(self) -> None:
        """Same as above but the user rejects the approval; the agent must
        receive `approved=False`."""
        request_content = _make_function_approval_request_content()

        agent = _make_multi_response_agent(
            responses=[
                AgentResponse(messages=[Message(role="assistant", contents=[request_content])]),
                AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("ok")])]),
            ]
        )
        server = _make_server(agent)

        first = await _post(server, stream=False)
        approval_request_id = next(
            item["id"] for item in first.json()["output"] if item["type"] == "mcp_approval_request"
        )

        second = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "mcp_approval_response",
                        "approval_request_id": approval_request_id,
                        "approve": False,
                    }
                ],
                "stream": False,
            },
        )
        assert second.status_code == 200

        second_call_kwargs = agent.run.call_args_list[1].kwargs
        approval_responses = [
            c for m in second_call_kwargs["messages"] for c in m.contents if c.type == "function_approval_response"
        ]
        assert len(approval_responses) == 1
        assert approval_responses[0].approved is False

    async def test_approval_response_referencing_unknown_id_fails(self) -> None:
        """Sending an `mcp_approval_response` for a request id that was
        never persisted must surface as a ``response.failed`` event whose
        ``error.message`` contains the missing approval request id."""
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("ok")])])
        )
        server = _make_server(agent)

        resp = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "mcp_approval_response",
                        "approval_request_id": "apr_unknown",
                        "approve": True,
                    }
                ],
                "stream": False,
            },
        )
        # The handler converts the underlying KeyError into a terminal
        # ``response.failed`` event, so non-streaming callers see HTTP 200
        # with status="failed" and a meaningful error message rather than
        # a generic 5xx response.
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "failed"
        error: dict[str, Any] = body.get("error") or {}
        assert "apr_unknown" in (error.get("message") or "")


# endregion


# region Checkpoint context validation


class TestCheckpointContextValidation:
    @pytest.mark.parametrize(
        ("context_field", "bad_id"),
        [
            ("previous_response_id", "../../escape"),
            ("conversation_id", "foo/bar"),
            ("response_id", "..\\..\\escape"),
        ],
    )
    async def test_workflow_rejects_invalid_checkpoint_scope(
        self,
        context_field: str,
        bad_id: str,
    ) -> None:
        agent = _WorkflowAgentMock()
        agent.run = MagicMock()
        agent.context_providers = []
        agent.workflow = MagicMock()
        agent.workflow.name = "workflow"
        agent.workflow._runner_context.has_checkpointing.return_value = False
        server = ResponsesHostServer(agent, store=InMemoryResponseProvider())

        context_kwargs: dict[str, Any] = {"response_id": "response-current", "mode_flags": MagicMock()}
        request = CreateResponse(model="m", input="hi")
        if context_field == "previous_response_id":
            request = CreateResponse(model="m", input="hi", previous_response_id=bad_id)
            context_kwargs["previous_response_id"] = bad_id
        else:
            context_kwargs[context_field] = bad_id

        with patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])):
            events = [
                event
                async for event in server._handle_response(  # pyright: ignore[reportPrivateUsage]
                    request,
                    ResponseContext(**context_kwargs),
                    asyncio.Event(),
                )
            ]

        failed_events = [
            event for event in events if isinstance(event, Mapping) and event.get("type") == "response.failed"
        ]
        assert len(failed_events) == 1
        failed_event = cast(Mapping[str, Any], failed_events[0])
        response = cast(Mapping[str, Any], failed_event["response"])
        error = cast(Mapping[str, Any], response["error"])
        assert "Invalid context id" in error["message"]
        agent.run.assert_not_called()

    # endregion


# region Agent lifecycle (lazy entry & OAuth consent surfacing)


def _make_consent_error(
    url: str = "https://consent.example.com/auth",
    name: str = "Foundry Toolbox",
    source_type: str = "mcp",
) -> Exception:
    """Build an exception wrapping a Foundry MCP gateway consent error.

    Mirrors the real-world wrapping produced by ``MCPStreamableHTTPTool.__aenter__``,
    which catches connection-time ``MCPError``s and re-raises them as a
    ``ToolExecutionException`` (an ``AgentFrameworkException`` subclass) with the
    original error attached via ``inner_exception``. ``consent_url_from_error``
    then finds the wrapped ``MCPError`` in ``exc.args``.

    The MCPError message uses the structured Foundry MCP gateway format:
    a human-readable prefix followed by a JSON document describing each
    failed tool source and its consent URL.
    """
    from agent_framework.exceptions import ToolExecutionException

    payload = json.dumps({
        "errors": [
            {
                "name": name,
                "type": source_type,
                "error": {
                    "code": "CONSENT_REQUIRED",
                    "message": url,
                },
            }
        ]
    })
    message = f"tools/list failed for 1 tool source(s), succeeded for 0 tool source(s) {payload}"
    inner = MCPError(CONSENT_ERROR_CODE, message)
    return ToolExecutionException("MCP consent required", inner_exception=inner)


class TestConsentUrlFromError:
    def test_returns_consent_url_when_inner_arg_is_consent_mcp_error(self) -> None:
        exc = _make_consent_error("https://example.com/consent", name="my-tool")
        assert consent_url_from_error(exc) == [ConsentError(name="my-tool", consent_url="https://example.com/consent")]

    def test_returns_consent_url_for_a2a_preview_source(self) -> None:
        exc = _make_consent_error(
            "https://example.com/a2a-consent",
            name="work-iq",
            source_type="a2a_preview",
        )
        assert consent_url_from_error(exc) == [
            ConsentError(name="work-iq", consent_url="https://example.com/a2a-consent")
        ]

    def test_returns_none_when_no_mcp_error_in_args(self) -> None:
        assert consent_url_from_error(Exception("boom")) is None

    def test_returns_none_when_mcp_error_has_different_code(self) -> None:
        inner = MCPError(-32000, "some other error")
        exc = Exception("wrapped", inner)
        assert consent_url_from_error(exc) is None

    def test_returns_none_for_bare_mcp_error_without_wrapping(self) -> None:
        # `args` of a bare MCPError holds the message string, not an MCPError
        # instance, so it does not match the wrapping pattern produced by the
        # MCP client when it bubbles consent errors up.
        bare = MCPError(CONSENT_ERROR_CODE, "https://x")
        assert consent_url_from_error(bare) is None

    def test_returns_none_when_message_has_no_json(self) -> None:
        from agent_framework.exceptions import ToolExecutionException

        inner = MCPError(CONSENT_ERROR_CODE, "no json here")
        exc = ToolExecutionException("MCP consent required", inner_exception=inner)
        assert consent_url_from_error(exc) is None


class TestOAuthConsentLinkPolicy:
    def test_omitted_allowlist_preserves_existing_safe_https_behavior(self) -> None:
        allowed_origins = _normalize_allowed_oauth_consent_origins(None)

        assert allowed_origins is None
        assert _is_allowed_oauth_consent_link("https://external.example/authorize", allowed_origins)
        assert not _is_allowed_oauth_consent_link("http://external.example/authorize", allowed_origins)
        assert not _is_allowed_oauth_consent_link("javascript:alert(1)", allowed_origins)

    def test_empty_allowlist_rejects_all_origins(self) -> None:
        allowed_origins = _normalize_allowed_oauth_consent_origins([])

        assert not _is_allowed_oauth_consent_link("https://external.example/authorize", allowed_origins)

    @pytest.mark.parametrize(
        "consent_link",
        [
            "https://auth.example.com/authorize?state=1",
            "https://auth.example.com:443/authorize",
            "https://login.partner.example:8443/consent",
        ],
    )
    def test_configured_allowlist_accepts_matching_origins(self, consent_link: str) -> None:
        allowed_origins = _normalize_allowed_oauth_consent_origins([
            "https://auth.example.com",
            "https://login.partner.example:8443",
        ])

        assert _is_allowed_oauth_consent_link(consent_link, allowed_origins)

    def test_configured_allowlist_rejects_other_safe_https_origins(self) -> None:
        allowed_origins = _normalize_allowed_oauth_consent_origins(["https://auth.example.com"])

        assert not _is_allowed_oauth_consent_link("https://other.example.com/authorize", allowed_origins)

    def test_configured_allowlist_still_rejects_unsafe_links(self) -> None:
        allowed_origins = _normalize_allowed_oauth_consent_origins(["https://auth.example.com"])

        assert not _is_allowed_oauth_consent_link("http://auth.example.com/authorize", allowed_origins)
        assert not _is_allowed_oauth_consent_link(None, allowed_origins)

    @pytest.mark.parametrize(
        "origin",
        [
            "http://auth.example.com",
            "https://auth.example.com/path",
            "https://auth.example.com?tenant=1",
        ],
    )
    def test_invalid_allowlist_origin_raises(self, origin: str) -> None:
        with pytest.raises(ValueError, match="origin"):
            _normalize_allowed_oauth_consent_origins([origin])


class TestAgentLifecycle:
    async def test_factory_agent_is_entered_and_exited_for_each_request(self) -> None:
        agents: list[MagicMock] = []

        def create_agent() -> MagicMock:
            agent = _make_agent(
                response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
            )
            agents.append(agent)
            return agent

        server = _make_server(create_agent)

        await _post(server, input_text="first", stream=False)
        await _post(server, input_text="second", stream=False)

        assert len(agents) == 2
        assert [agent.__aenter__.await_count for agent in agents] == [1, 1]
        assert [agent.__aexit__.await_count for agent in agents] == [1, 1]

    async def test_agent_entered_lazily_on_first_request(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        server = _make_server(agent)
        # Construction must not enter the agent.
        assert agent.__aenter__.await_count == 0

        await _post(server, input_text="hello", stream=False)
        assert agent.__aenter__.await_count == 1

    async def test_agent_entered_only_once_across_requests(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        server = _make_server(agent)

        await _post(server, input_text="first", stream=False)
        await _post(server, input_text="second", stream=False)
        await _post(server, input_text="third", stream=False)
        assert agent.__aenter__.await_count == 1

    async def test_cleanup_exits_agent_and_allows_reentry(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        server = _make_server(agent)

        await _post(server, input_text="hello", stream=False)
        assert agent.__aenter__.await_count == 1
        assert agent.__aexit__.await_count == 0

        await server._cleanup_agent()  # pyright: ignore[reportPrivateUsage]
        assert agent.__aexit__.await_count == 1

        # Cleanup is idempotent.
        await server._cleanup_agent()  # pyright: ignore[reportPrivateUsage]
        assert agent.__aexit__.await_count == 1

        # After cleanup, a follow-up request re-enters the agent.
        await _post(server, input_text="again", stream=False)
        assert agent.__aenter__.await_count == 2

    async def test_failed_entry_does_not_cache_stack(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        agent.__aenter__.side_effect = [_make_consent_error(), None]
        server = _make_server(agent)

        await _post(server, input_text="first", stream=False)
        # Failed entry must leave the stack empty so the next request retries.
        await _post(server, input_text="second", stream=False)
        assert agent.__aenter__.await_count == 2


@pytest.mark.xdist_group("session_isolation")
class TestOAuthConsentSurfacing:
    async def test_explicit_none_origin_allowlist_accepts_any_safe_https_consent(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        agent.__aenter__.side_effect = _make_consent_error("https://external.example/authorize")
        server = _make_server(agent, allowed_oauth_consent_origins=None)

        resp = await _post(server, input_text="hello", stream=False)
        body = resp.json()

        assert body["status"] == "incomplete"
        oauth_items = [item for item in body["output"] if item["type"] == "oauth_consent_request"]
        assert [item["consent_link"] for item in oauth_items] == ["https://external.example/authorize"]

    async def test_configured_origin_allowlist_accepts_connect_time_consent(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        agent.__aenter__.side_effect = _make_consent_error("https://auth.example.com/authorize?state=1")
        server = _make_server(agent, allowed_oauth_consent_origins=["https://auth.example.com"])

        resp = await _post(server, input_text="hello", stream=False)

        assert resp.json()["status"] == "incomplete"

    async def test_configured_origin_allowlist_rejects_connect_time_consent(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        agent.__aenter__.side_effect = _make_consent_error("https://other.example.com/authorize")
        server = _make_server(agent, allowed_oauth_consent_origins=["https://auth.example.com"])

        with caplog.at_level(logging.ERROR):
            resp = await _post(server, input_text="hello", stream=False)
        body = resp.json()

        assert body["status"] == "failed"
        assert not any(item["type"] == "oauth_consent_request" for item in body["output"])
        assert "must include an allowed safe HTTPS consent link" in body["error"]["message"]
        assert "must include an allowed safe HTTPS consent link" not in caplog.text
        assert "phase=OAuth consent validation" in caplog.text
        assert f"response_id={body['id']}" in caplog.text
        assert "error_type=ValueError" in caplog.text
        agent.run.assert_not_called()

    async def test_non_streaming_consent_error_emits_oauth_output_item(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        agent.__aenter__.side_effect = _make_consent_error("https://consent.example.com/auth")
        server = _make_server(agent)

        resp = await _post(server, input_text="hello", stream=False)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "incomplete"
        assert body.get("incomplete_details") is None

        oauth_items = [it for it in body["output"] if it["type"] == "oauth_consent_request"]
        assert len(oauth_items) == 1
        assert oauth_items[0]["consent_link"] == "https://consent.example.com/auth"
        assert oauth_items[0]["server_label"] == "Foundry Toolbox"

        # The agent must not be run when entry fails.
        agent.run.assert_not_called()

    async def test_streaming_consent_error_emits_oauth_output_item(self) -> None:
        agent = _make_agent(stream_updates=[AgentResponseUpdate(contents=[Content.from_text("hi")], role="assistant")])
        agent.__aenter__.side_effect = _make_consent_error("https://consent.example.com/auth")
        server = _make_server(agent)

        resp = await _post(server, input_text="hello", stream=True)
        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)

        assert types[0] == "response.created"
        assert types[1] == "response.in_progress"
        assert types[-1] == "response.incomplete"
        incomplete = next(event for event in events if event["event"] == "response.incomplete")
        assert incomplete["data"]["response"].get("incomplete_details") is None

        added = [e for e in events if e["event"] == "response.output_item.added"]
        oauth_added = [e for e in added if e["data"]["item"]["type"] == "oauth_consent_request"]
        assert len(oauth_added) == 1
        assert oauth_added[0]["data"]["item"]["consent_link"] == "https://consent.example.com/auth"
        assert oauth_added[0]["data"]["item"]["server_label"] == "Foundry Toolbox"

        done = [e for e in events if e["event"] == "response.output_item.done"]
        assert any(e["data"]["item"]["type"] == "oauth_consent_request" for e in done)

        agent.run.assert_not_called()

    async def test_non_consent_error_during_entry_propagates(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        agent.__aenter__.side_effect = RuntimeError("boom")
        server = _make_server(agent)

        resp = await _post(server, input_text="hello", stream=False)
        # Non-consent errors are not swallowed: the response is marked failed
        # and no `oauth_consent_request` item is emitted. The exception
        # message is propagated to the client via ``error.message``.
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "failed"
        assert not any(it["type"] == "oauth_consent_request" for it in body.get("output", []))
        error: dict[str, Any] = body.get("error") or {}
        assert error.get("message") == "An internal server error occurred."
        agent.run.assert_not_called()

    async def test_retry_after_consent_succeeds(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hello!")])])
        )
        agent.__aenter__.side_effect = [_make_consent_error("https://consent.example.com/auth"), None]
        server = _make_server(agent)

        # First request surfaces consent; agent.run is not called.
        resp1 = await _post(server, input_text="first", stream=False)
        assert resp1.status_code == 200
        body1 = resp1.json()
        oauth = [it for it in body1["output"] if it["type"] == "oauth_consent_request"]
        assert len(oauth) == 1
        agent.run.assert_not_called()

        # After the user authenticates, the next request enters successfully.
        resp2 = await _post(server, input_text="second", stream=False, previous_response_id=body1["id"])
        assert resp2.status_code == 200
        body2 = resp2.json()
        assert body2["status"] == "completed"
        assert any(it["type"] == "message" for it in body2["output"])
        assert agent.__aenter__.await_count == 2
        agent.run.assert_called_once()

    async def test_connect_time_consent_preserves_an_existing_session(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hello!")])])
        )
        session_store = SessionStore()
        server = _make_server(agent, session_store=session_store)

        first = await _post(server, input_text="first", stream=False)
        first_response_id = first.json()["id"]
        session = await session_store.get(first_response_id)
        assert session is not None
        session.state["marker"] = "preserved"
        await session_store.set(first_response_id, session)

        await server._cleanup_agent()  # pyright: ignore[reportPrivateUsage]
        agent.__aenter__.side_effect = _make_consent_error()
        consent = await _post(
            server,
            input_text="second",
            stream=False,
            previous_response_id=first_response_id,
        )
        assert consent.json()["status"] == "incomplete"

        preserved = await session_store.get(consent.json()["id"])
        assert preserved is not None
        assert preserved.state["marker"] == "preserved"

    async def test_recovered_consent_is_tracked_and_not_emitted_twice(self) -> None:
        from azure.ai.agentserver.responses._id_generator import IdGenerator
        from azure.ai.agentserver.responses.aio import ResponseEventStream
        from azure.ai.agentserver.responses.models import OAuthConsentRequestOutputItem, ResponseObject

        stream = ResponseEventStream(response_id="response-1")
        stream.emit_created()
        stream.emit_in_progress()
        oauth_item = OAuthConsentRequestOutputItem(
            id=IdGenerator.new_id("oacr"),
            response_id="response-1",
            type="oauth_consent_request",
            consent_link="https://consent.example.com/obo",
            server_label="Foundry Toolbox",
        )
        builder = stream.add_output_item(oauth_item["id"])
        builder.emit_added(oauth_item)
        builder.emit_done(oauth_item)

        recovered_response = cast(ResponseObject, stream.response)
        recovered_stream = ResponseEventStream(response=recovered_response, response_id="response-1")
        tracker = _OutputItemTracker(recovered_stream)
        assert tracker.oauth_consent_requested

        duplicate = Content.from_oauth_consent_request(
            consent_link="https://consent.example.com/obo",
            additional_properties={"openai": {"server_label": "Foundry Toolbox"}},
        )
        assert [event async for event in tracker.handle(duplicate)] == []

    async def test_mid_run_consent_is_persisted_without_an_incomplete_reason(self) -> None:
        raw_item = MagicMock()
        raw_item.server_label = "Foundry Toolbox"
        agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_oauth_consent_request(
                                consent_link="https://consent.example.com/obo",
                                raw_representation=raw_item,
                            )
                        ],
                    )
                ]
            )
        )
        response_store = InMemoryResponseProvider()
        server = _make_server(agent, response_store=response_store)

        resp = await _post(server, input_text="hello", stream=False)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "incomplete"
        assert body.get("incomplete_details") is None

        oauth_items = [item for item in body["output"] if item["type"] == "oauth_consent_request"]
        assert len(oauth_items) == 1
        assert oauth_items[0]["consent_link"] == "https://consent.example.com/obo"
        assert oauth_items[0]["server_label"] == "Foundry Toolbox"

    async def test_streaming_mid_run_consent_is_emitted_once_and_can_be_retried(self) -> None:
        consent = Content.from_oauth_consent_request(
            consent_link="https://consent.example.com/obo",
            additional_properties={"openai": {"server_label": "Foundry Toolbox"}},
        )

        async def consent_updates() -> AsyncIterator[AgentResponseUpdate]:
            yield AgentResponseUpdate(contents=[consent], role="assistant")
            yield AgentResponseUpdate(contents=[consent], role="assistant")

        async def success_updates() -> AsyncIterator[AgentResponseUpdate]:
            yield AgentResponseUpdate(contents=[Content.from_text("tool result")], role="assistant")

        agent = _make_agent(stream_updates=[])
        agent.run.side_effect = [
            ResponseStream(consent_updates(), finalizer=AgentResponse.from_updates),
            ResponseStream(success_updates(), finalizer=AgentResponse.from_updates),
        ]
        server = _make_server(agent)

        first = await _post(server, input_text="first", stream=True)
        assert first.status_code == 200
        events = _parse_sse_events(first.text)
        oauth_items = [
            event
            for event in events
            if event["event"] == "response.output_item.added"
            and event["data"]["item"]["type"] == "oauth_consent_request"
        ]
        assert len(oauth_items) == 1
        incomplete = next(event for event in events if event["event"] == "response.incomplete")
        assert incomplete["data"]["response"].get("incomplete_details") is None

        response_id = incomplete["data"]["response"]["id"]
        second = await _post(server, input_text="second", stream=False, previous_response_id=response_id)
        assert second.status_code == 200
        assert second.json()["status"] == "completed"
        assert agent.run.call_count == 2

    @pytest.mark.parametrize(
        "consent_link",
        [
            "http://consent.example.com/obo",
            "javascript:alert(1)",
            "https://user@consent.example.com/obo",
            "https://consent.example.com:invalid/obo",
            "https://cons ent.example.com/obo",
            "https://%zz.example.com/obo",
            "https://%0d%0a.example.com/obo",
            "https://[::::]/obo",
            "https://[example.com]/obo",
            "https://[::1]evil.com/obo",
        ],
    )
    async def test_mid_run_consent_rejects_unsafe_links(self, consent_link: str) -> None:
        agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[Content.from_oauth_consent_request(consent_link=consent_link)],
                    )
                ]
            )
        )
        server = _make_server(agent)

        resp = await _post(server, input_text="hello", stream=False)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "failed"
        assert not any(item["type"] == "oauth_consent_request" for item in body["output"])

    async def test_mid_run_consent_rejects_origin_outside_configured_allowlist(self) -> None:
        agent = _make_agent(
            response=AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[
                            Content.from_oauth_consent_request(
                                consent_link="https://other.example.com/authorize",
                            )
                        ],
                    )
                ]
            )
        )
        server = _make_server(agent, allowed_oauth_consent_origins=["https://auth.example.com"])

        resp = await _post(server, input_text="hello", stream=False)
        body = resp.json()

        assert body["status"] == "failed"
        assert not any(item["type"] == "oauth_consent_request" for item in body["output"])

    async def test_connect_time_consent_rejects_unsafe_links(self) -> None:
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )
        agent.__aenter__.side_effect = _make_consent_error("javascript:alert(1)")
        server = _make_server(agent)

        resp = await _post(server, input_text="hello", stream=False)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "failed"
        assert not any(item["type"] == "oauth_consent_request" for item in body["output"])
        agent.run.assert_not_called()


# endregion

# region Error handling (response.failed surfacing)


class TestIncompleteFinishReasonSurfacing:
    """A turn the model stopped early must end as ``incomplete`` with the reason, not ``completed``.

    Regression coverage for https://github.com/microsoft/agent-framework/issues/8475: the
    underlying chat completion reported ``finish_reason="content_filter"`` but the hosted
    ``/responses`` payload said ``status="completed"`` with no trace of the filter.
    """

    @staticmethod
    def _filtered_agent(*, finish_reason: FinishReasonLiteral) -> MagicMock:
        return _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_text("I'm sorry, but I cannot assist with that request.")],
                    role="assistant",
                    finish_reason=finish_reason,
                )
            ]
        )

    async def test_non_streaming_content_filter_marks_response_incomplete(self) -> None:
        server = _make_server(self._filtered_agent(finish_reason="content_filter"))

        resp = await _post(server, input_text="hello", stream=False)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "incomplete"
        assert body["incomplete_details"] == {"reason": "content_filter"}
        assert body.get("error") is None

        # The refusal text is still delivered so the caller can show it if it chooses to.
        messages = [it for it in body["output"] if it["type"] == "message"]
        assert len(messages) == 1
        assert messages[0]["content"][0]["text"] == "I'm sorry, but I cannot assist with that request."

    async def test_streaming_content_filter_emits_response_incomplete(self) -> None:
        server = _make_server(self._filtered_agent(finish_reason="content_filter"))

        resp = await _post(server, input_text="hello", stream=True)
        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)

        assert types[-1] == "response.incomplete"
        assert "response.completed" not in types
        incomplete = events[-1]["data"]["response"]
        assert incomplete["status"] == "incomplete"
        assert incomplete["incomplete_details"] == {"reason": "content_filter"}
        # The text item itself still closes normally before the terminal event.
        assert "response.output_text.done" in types

    async def test_length_finish_reason_maps_to_max_output_tokens(self) -> None:
        server = _make_server(self._filtered_agent(finish_reason="length"))

        resp = await _post(server, input_text="hello", stream=False)
        body = resp.json()
        assert body["status"] == "incomplete"
        assert body["incomplete_details"] == {"reason": "max_output_tokens"}

    async def test_normal_finish_reasons_still_complete(self) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("part one")], role="assistant"),
                AgentResponseUpdate(contents=[Content.from_text(" part two")], role="assistant", finish_reason="stop"),
            ]
        )
        server = _make_server(agent)

        resp = await _post(server, input_text="hello", stream=False)
        body = resp.json()
        assert body["status"] == "completed"
        assert body.get("incomplete_details") is None

    async def test_content_filter_persists_across_later_updates_in_the_turn(self) -> None:
        """A filter mid-turn is not erased by a later update that finishes normally."""
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(
                    contents=[Content.from_text("filtered")], role="assistant", finish_reason="content_filter"
                ),
                AgentResponseUpdate(contents=[Content.from_text("trailing")], role="assistant", finish_reason="stop"),
            ]
        )
        server = _make_server(agent)

        resp = await _post(server, input_text="hello", stream=False)
        body = resp.json()
        assert body["status"] == "incomplete"
        assert body["incomplete_details"] == {"reason": "content_filter"}

    async def test_content_filter_takes_precedence_over_length(self) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("cut")], role="assistant", finish_reason="length"),
                AgentResponseUpdate(
                    contents=[Content.from_text("filtered")], role="assistant", finish_reason="content_filter"
                ),
            ]
        )
        server = _make_server(agent)

        resp = await _post(server, input_text="hello", stream=False)
        body = resp.json()
        assert body["incomplete_details"] == {"reason": "content_filter"}

    async def test_incomplete_reason_survives_checkpoint_recovery(self) -> None:
        """Resilient recovery rebuilds the tracker from the persisted response; the marker must ride along.

        A filtered update followed by a crash and a later ``stop`` update must still end ``incomplete``.
        """
        stream = ResponseEventStream(response_id="resp_filtered")
        stream.emit_created()
        stream.emit_in_progress()
        tracker = _OutputItemTracker(stream)
        tracker.record_finish_reason("content_filter")
        assert stream.response["internal_metadata"][_INCOMPLETE_REASON_KEY] == "content_filter"

        # Simulate recovery: a fresh tracker over the checkpointed response snapshot.
        recovered = _OutputItemTracker(stream)
        assert recovered.incomplete_reason == ResponseIncompleteReason.CONTENT_FILTER
        recovered.record_finish_reason("stop")
        assert recovered.incomplete_reason == ResponseIncompleteReason.CONTENT_FILTER

        # A stream that was never marked restores nothing.
        assert _OutputItemTracker(ResponseEventStream(response_id="resp_clean")).incomplete_reason is None

    @pytest.mark.parametrize(
        ("stream", "finish_reason", "expected_reason"),
        [
            (False, "content_filter", "content_filter"),
            (False, "length", "max_output_tokens"),
            (True, "content_filter", "content_filter"),
            (True, "length", "max_output_tokens"),
        ],
    )
    async def test_sixteen_public_metadata_keys_keep_truncated_output(
        self,
        stream: bool,
        finish_reason: FinishReasonLiteral,
        expected_reason: str,
    ) -> None:
        """A full public metadata map must not turn a truncated turn into a failure or drop its text."""
        metadata = _public_metadata(16)
        expected_text = "I'm sorry, but I cannot assist with that request."
        server = _make_server(self._filtered_agent(finish_reason=finish_reason))

        resp = await _post(server, input_text="hello", stream=stream, metadata=metadata, store=True)
        assert resp.status_code == 200
        if stream:
            events = _parse_sse_events(resp.text)
            event_types = _sse_event_types(events)
            assert event_types[-1] == "response.incomplete"
            assert "response.failed" not in event_types
            assert "response.completed" not in event_types
            body = events[-1]["data"]["response"]
            done_text = [event["data"].get("text") for event in events if event["event"] == "response.output_text.done"]
            assert expected_text in done_text
        else:
            body = resp.json()

        assert body["status"] == "incomplete"
        assert body["incomplete_details"] == {"reason": expected_reason}
        assert body.get("error") is None
        assert body.get("metadata") == metadata
        assert "_internal_metadata" not in body["metadata"]
        assert "internal_metadata" not in body
        messages = [item for item in body["output"] if item["type"] == "message"]
        assert len(messages) == 1
        assert messages[0]["content"][0]["text"] == expected_text

        stored = await _get_response(server, body["id"])
        assert stored.status_code == 200
        stored_body = stored.json()
        assert stored_body["status"] == "incomplete"
        assert stored_body["incomplete_details"] == {"reason": expected_reason}
        assert stored_body.get("error") is None
        assert stored_body.get("metadata") == metadata
        assert "internal_metadata" not in stored_body
        stored_messages = [item for item in stored_body["output"] if item["type"] == "message"]
        assert len(stored_messages) == 1
        assert stored_messages[0]["content"][0]["text"] == expected_text

    async def test_forged_internal_metadata_does_not_mark_a_completed_turn_incomplete(self) -> None:
        agent = _make_agent(
            stream_updates=[
                AgentResponseUpdate(contents=[Content.from_text("hello")], role="assistant", finish_reason="stop"),
            ]
        )
        server = _make_server(agent)
        forged = json.dumps({_INCOMPLETE_REASON_KEY: "content_filter"})

        resp = await _post(
            server,
            input_text="hello",
            stream=False,
            metadata={"source": "client", "_internal_metadata": forged},
            store=True,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"
        assert body.get("incomplete_details") is None
        assert body.get("metadata") == {"source": "client"}

    async def test_workflow_agent_content_filter_marks_response_incomplete(self) -> None:
        workflow_agent = _build_text_workflow_agent("filtered by workflow", finish_reason="content_filter")
        server = _make_server(workflow_agent)

        resp = await _post(server, input_text="hi", stream=False)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "incomplete"
        assert body["incomplete_details"] == {"reason": "content_filter"}


class TestResponseFailedSurfacing:
    """Tests that exceptions raised by the hosted agent are converted into
    terminal ``response.failed`` events carrying a stable public message,
    rather than propagating as 5xx HTTP errors or exposing exception details.
    """

    async def test_non_streaming_run_failure_emits_response_failed(self) -> None:
        private_error_detail = "non-stream-secret at C:\\sensitive\\non_stream.py"
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("hi")])])
        )

        def run_failure(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del args, kwargs
            return ResponseStream(
                _raising_updates(private_error_detail),
                finalizer=AgentResponse.from_updates,
            )

        agent.run = MagicMock(side_effect=run_failure)
        server = _make_server(agent)

        resp = await _post(server, input_text="hello", stream=False)

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "failed"
        error: dict[str, Any] = body.get("error") or {}
        assert error.get("message") == "An internal server error occurred."
        assert private_error_detail not in resp.text

    async def test_streaming_run_failure_emits_response_failed(self) -> None:
        private_error_detail = "stream-secret at C:\\sensitive\\stream.py"

        async def _raise_stream() -> AsyncIterator[AgentResponseUpdate]:
            yield AgentResponseUpdate(contents=[Content.from_text("partial ")], role="assistant")
            raise RuntimeError(private_error_detail)

        agent = _RawAgentMock()
        agent.id = "test-agent"
        agent.name = "Test Agent"
        agent.description = "A mock agent for testing"
        agent.context_providers = []
        agent.default_options = {}
        agent.client = MagicMock()
        agent.client.STORES_BY_DEFAULT = False

        def create_session(*, session_id: str | None = None) -> AgentSession:
            return AgentSession(session_id=session_id)

        agent.create_session = MagicMock(side_effect=create_session)

        def run_streaming(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del args
            assert kwargs.get("stream") is True
            return ResponseStream(_raise_stream(), finalizer=AgentResponse.from_updates)

        agent.run = MagicMock(side_effect=run_streaming)
        server = _make_server(agent)

        resp = await _post(server, input_text="hello", stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)
        assert types[0] == "response.created"
        assert types[1] == "response.in_progress"
        # Last lifecycle event must be ``response.failed``, never ``response.completed``.
        assert types[-1] == "response.failed"
        assert "response.completed" not in types

        failed = [e for e in events if e["event"] == "response.failed"]
        assert len(failed) == 1
        response_payload: dict[str, Any] = failed[0]["data"].get("response") or {}
        error: dict[str, Any] = response_payload.get("error") or {}
        assert error.get("message") == "An internal server error occurred."
        assert response_payload["id"] == events[0]["data"]["response"]["id"]
        assert private_error_detail not in resp.text

    async def test_streaming_run_failure_drains_pending_output_item(self) -> None:
        """If a streaming output item was open when the failure happens, the
        handler must close it before emitting ``response.failed`` so the SSE
        stream stays well-formed (every ``output_item.added`` has a matching
        ``output_item.done``).
        """

        async def _raise_stream() -> AsyncIterator[AgentResponseUpdate]:
            # Open a text output item, then blow up before it closes.
            yield AgentResponseUpdate(contents=[Content.from_text("hello ")], role="assistant")
            raise RuntimeError("mid-item kaboom")

        agent = _RawAgentMock()
        agent.id = "test-agent"
        agent.name = "Test Agent"
        agent.description = "A mock agent for testing"
        agent.context_providers = []
        agent.default_options = {}
        agent.client = MagicMock()
        agent.client.STORES_BY_DEFAULT = False

        def create_session(*, session_id: str | None = None) -> AgentSession:
            return AgentSession(session_id=session_id)

        agent.create_session = MagicMock(side_effect=create_session)

        def run_streaming(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del args, kwargs
            return ResponseStream(_raise_stream(), finalizer=AgentResponse.from_updates)

        agent.run = MagicMock(side_effect=run_streaming)
        server = _make_server(agent)

        resp = await _post(server, input_text="hello", stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)
        assert types.count("response.output_item.added") == types.count("response.output_item.done")
        assert types[-1] == "response.failed"

    async def test_streaming_run_failure_includes_usage(self) -> None:
        agent = _make_agent()

        def run_failure(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del args, kwargs
            return ResponseStream(
                _raising_updates(
                    "usage failure",
                    initial_updates=[
                        AgentResponseUpdate(
                            contents=[
                                Content.from_usage({
                                    "input_token_count": 8,
                                    "output_token_count": 3,
                                    "cache_read_input_token_count": 2,
                                    "reasoning_output_token_count": 1,
                                })
                            ],
                            role="assistant",
                        )
                    ],
                ),
                finalizer=AgentResponse.from_updates,
            )

        agent.run = MagicMock(side_effect=run_failure)
        server = _make_server(agent)

        resp = await _post(server, input_text="hello", stream=True)

        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)
        assert types[-1] == "response.failed"
        assert "response.completed" not in types
        failed_response = events[-1]["data"]["response"]
        assert failed_response["usage"] == {
            "input_tokens": 8,
            "input_tokens_details": {"cached_tokens": 2, "cache_write_tokens": 0},
            "output_tokens": 3,
            "output_tokens_details": {"reasoning_tokens": 1},
            "total_tokens": 11,
        }

    async def test_workflow_agent_run_failure_emits_response_failed(self) -> None:
        """Exceptions raised by a hosted ``WorkflowAgent`` are converted into a
        terminal ``response.failed`` event in the same way as the regular
        agent path.
        """
        workflow_agent = _build_text_workflow_agent("ignored")
        private_error_detail = "workflow-secret at C:\\sensitive\\workflow.py"

        def run_failure(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del args, kwargs
            return ResponseStream(
                _raising_updates(private_error_detail),
                finalizer=AgentResponse.from_updates,
            )

        # Patch the public ``run`` to fail. ``_handle_inner_workflow`` only
        # invokes the agent once (no checkpoint to restore on a fresh
        # request), so this is the call that will raise.
        with patch.object(workflow_agent, "run", side_effect=run_failure):
            server = _make_server(workflow_agent)
            resp = await _post(server, input_text="hello", stream=False)

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "failed"
        error: dict[str, Any] = body.get("error") or {}
        assert error.get("message") == "An internal server error occurred."
        assert private_error_detail not in resp.text

    @pytest.mark.parametrize("sensitive_data", [False, True])
    async def test_failure_diagnostics_respect_sensitive_data(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        sensitive_data: bool,
    ) -> None:
        private_error_detail = "foundry-diagnostic-secret at C:\\sensitive\\foundry.py"
        monkeypatch.setattr(OBSERVABILITY_SETTINGS, "enable_instrumentation", True)
        monkeypatch.setattr(OBSERVABILITY_SETTINGS, "enable_sensitive_data", sensitive_data)
        agent = _make_agent(
            response=AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text("unused")])])
        )

        def run_failure(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            del args, kwargs
            return ResponseStream(
                _raising_updates(private_error_detail),
                finalizer=AgentResponse.from_updates,
            )

        agent.run = MagicMock(side_effect=run_failure)
        server = _make_server(agent)

        with caplog.at_level(logging.ERROR, logger="agent_framework_foundry_hosting._responses"):
            resp = await _post(server, input_text="hello", stream=True)

        body = _parse_sse_events(resp.text)[-1]["data"]["response"]
        assert body["status"] == "failed"
        assert body["error"]["message"] == "An internal server error occurred."
        assert private_error_detail not in resp.text
        assert f"response_id={body['id']}" in caplog.text
        assert "phase=response production" in caplog.text
        assert "error_type=RuntimeError" in caplog.text
        assert (private_error_detail in caplog.text) is sensitive_data
        records = [
            record
            for record in caplog.records
            if record.name == "agent_framework_foundry_hosting._responses"
            and "phase=response production" in record.getMessage()
        ]
        assert len(records) == 1
        assert bool(records[0].exc_info) is sensitive_data


# endregion

# region Workflow agent hosting (end-to-end)


class _ToolApprovalWorkflowAgentMock(SupportsAgentRun):
    """Inner agent for a hosted ``WorkflowAgent`` whose first run emits a
    ``FunctionApprovalRequestContent`` and whose follow-up run (after
    receiving a ``FunctionApprovalResponseContent`` in its inputs) returns a
    final assistant text response.

    Mirrors a real agent whose tool invocation requires user approval. Used
    here to exercise the full HTTP pipeline through ``ResponsesHostServer``
    when the hosted agent is a ``WorkflowAgent`` containing a tool-approval
    flow.
    """

    def __init__(
        self,
        name: str,
        *,
        tool_name: str = "delete_file",
        tool_arguments: dict[str, Any] | None = None,
        approval_request_ids: Sequence[str] | None = None,
        final_text: str = "done",
    ) -> None:
        self.id = str(uuid.uuid4())
        self.name = name
        self.description: str | None = None
        self._tool_name = tool_name
        self._tool_arguments = tool_arguments or {"path": "/tmp/example"}
        self._approval_request_ids: list[str] = list(approval_request_ids) if approval_request_ids else []
        self._final_text = final_text
        self.run_count = 0
        self.last_run_messages: list[Message] = []

    def create_session(self, **kwargs: Any) -> AgentSession:
        del kwargs
        return AgentSession()

    def get_session(self, service_session_id: str | ServiceSessionId, *, session_id: str | None = None) -> AgentSession:
        del service_session_id, session_id
        return AgentSession()

    def _next_request_id(self) -> str:
        # Stable across calls: when the workflow checkpoint round-trips through
        # restore, ``AgentExecutor`` re-invokes the inner agent during replay.
        # We must surface the *same* approval request id on each invocation so
        # the workflow's pending-request id matches the id the test echoes
        # back as ``mcp_approval_response``.
        if self._approval_request_ids:
            return self._approval_request_ids[0]
        return str(uuid.uuid4())

    def _build_approval_request(self) -> Content:
        request_id = self._next_request_id()
        function_call = Content.from_function_call(
            call_id=request_id,
            name=self._tool_name,
            arguments=self._tool_arguments,
            additional_properties={"server_label": "test_server"},
        )
        return Content.from_function_approval_request(id=request_id, function_call=function_call)

    @overload
    def run(
        self,
        messages: str | Content | Message | Sequence[str | Content | Message] | None = ...,
        *,
        stream: Literal[False] = ...,
        session: AgentSession | None = ...,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse[Any]]: ...

    @overload
    def run(
        self,
        messages: str | Content | Message | Sequence[str | Content | Message] | None = ...,
        *,
        stream: Literal[True],
        session: AgentSession | None = ...,
        **kwargs: Any,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]: ...

    def run(
        self,
        messages: str | Content | Message | Sequence[str | Content | Message] | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse] | ResponseStream[AgentResponseUpdate, AgentResponse]:
        del session
        assert stream is True, "The inner agent only runs in stream mode in Foundry Hosted Agents."
        return self._run_stream(messages=messages, **kwargs)

    @staticmethod
    def _normalize(
        messages: str | Content | Message | Sequence[str | Content | Message] | None,
    ) -> list[Message]:
        if messages is None:
            return []
        if isinstance(messages, str):
            return [Message(role="user", contents=[Content.from_text(text=messages)])]
        if isinstance(messages, Message):
            return [messages]
        if isinstance(messages, Content):
            return [Message(role="user", contents=[messages])]
        result: list[Message] = []
        for item in messages:
            if isinstance(item, Message):
                result.append(item)
            elif isinstance(item, Content):
                result.append(Message(role="user", contents=[item]))
            else:
                result.append(Message(role="user", contents=[Content.from_text(text=item)]))
        return result

    @staticmethod
    def _approval_responses_in(messages: list[Message]) -> list[Content]:
        return [c for m in messages for c in m.contents if c.type == "function_approval_response"]

    def _run_stream(
        self,
        messages: str | Content | Message | Sequence[str | Content | Message] | None = None,
        **kwargs: Any,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
        del kwargs
        normalized = self._normalize(messages)
        self.last_run_messages = normalized
        self.run_count += 1
        approvals = self._approval_responses_in(normalized)

        async def _iter() -> AsyncIterator[AgentResponseUpdate]:
            if approvals:
                yield AgentResponseUpdate(
                    contents=[Content.from_text(text=self._final_text)],
                    role="assistant",
                    author_name=self.name,
                )
                return
            yield AgentResponseUpdate(
                contents=[self._build_approval_request()],
                role="assistant",
                author_name=self.name,
            )

        return ResponseStream(_iter(), finalizer=AgentResponse.from_updates)


def _build_text_workflow_agent(text: str, *, finish_reason: FinishReasonLiteral | None = None) -> WorkflowAgent:
    """Build a minimal ``WorkflowAgent`` whose inner agent emits a fixed text."""

    class _TextAgent(SupportsAgentRun):
        def __init__(self, name: str, text: str, finish_reason: FinishReasonLiteral | None) -> None:
            self.id = str(uuid.uuid4())
            self.name = name
            self.description: str | None = None
            self._text = text
            self._finish_reason: FinishReasonLiteral | None = finish_reason

        def create_session(self, **kwargs: Any) -> AgentSession:
            del kwargs
            return AgentSession()

        def get_session(
            self, service_session_id: str | ServiceSessionId, *, session_id: str | None = None
        ) -> AgentSession:
            del service_session_id, session_id
            return AgentSession()

        @overload
        def run(
            self,
            messages: Any = ...,
            *,
            stream: Literal[False] = ...,
            session: AgentSession | None = ...,
            **kwargs: Any,
        ) -> Awaitable[AgentResponse[Any]]: ...

        @overload
        def run(
            self,
            messages: Any = ...,
            *,
            stream: Literal[True],
            session: AgentSession | None = ...,
            **kwargs: Any,
        ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]: ...

        def run(
            self,
            messages: Any = None,
            *,
            stream: bool = False,
            session: AgentSession | None = None,
            **kwargs: Any,
        ) -> Awaitable[AgentResponse] | ResponseStream[AgentResponseUpdate, AgentResponse]:
            del messages, session, kwargs
            assert stream is True, "The inner agent only runs in stream mode in Foundry Hosted Agents."
            text = self._text
            name = self.name
            finish_reason = self._finish_reason

            async def _aiter() -> AsyncIterator[AgentResponseUpdate]:
                yield AgentResponseUpdate(
                    contents=[Content.from_text(text=text)],
                    role="assistant",
                    author_name=name,
                    finish_reason=finish_reason,
                )

            return ResponseStream(_aiter(), finalizer=AgentResponse.from_updates)

    inner = _TextAgent("text-agent", text, finish_reason)

    @executor
    async def start(messages: list[Message], ctx: WorkflowContext[AgentExecutorRequest]) -> None:
        await ctx.send_message(AgentExecutorRequest(messages=messages, should_respond=True))

    workflow = WorkflowBuilder(start_executor=start).add_edge(start, inner).build()
    return WorkflowAgent(workflow=workflow, name="Text Workflow Agent")


class _MultiUpdateWorkflowAgentMock(SupportsAgentRun):
    """Inner agent that streams one update per text in a single ``run`` call, and tracks ``run_count``."""

    def __init__(
        self,
        name: str,
        texts: Sequence[str],
        *,
        gate: asyncio.Event | None = None,
        usage_snapshots: Sequence[UsageDetails] = (),
    ) -> None:
        self.id = str(uuid.uuid4())
        self.name = name
        self.description: str | None = None
        self._texts = list(texts)
        self._gate = gate
        self._usage_snapshots = list(usage_snapshots)
        self.run_count = 0
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    def create_session(self, **kwargs: Any) -> AgentSession:
        del kwargs
        return AgentSession()

    def get_session(self, service_session_id: str | ServiceSessionId, *, session_id: str | None = None) -> AgentSession:
        del service_session_id, session_id
        return AgentSession()

    @overload
    def run(
        self,
        messages: Any = ...,
        *,
        stream: Literal[False] = ...,
        session: AgentSession | None = ...,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse[Any]]: ...

    @overload
    def run(
        self,
        messages: Any = ...,
        *,
        stream: Literal[True],
        session: AgentSession | None = ...,
        **kwargs: Any,
    ) -> ResponseStream[AgentResponseUpdate, AgentResponse[Any]]: ...

    def run(
        self,
        messages: Any = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any,
    ) -> Awaitable[AgentResponse] | ResponseStream[AgentResponseUpdate, AgentResponse]:
        del messages, session, kwargs
        assert stream is True, "The inner agent only runs in stream mode in Foundry Hosted Agents."
        self.run_count += 1
        texts = self._texts
        name = self.name
        gate = self._gate
        usage_snapshots = self._usage_snapshots

        async def _aiter() -> AsyncIterator[AgentResponseUpdate]:
            self.started.set()
            if gate is not None:
                try:
                    await gate.wait()  # Simulates a stuck model/tool call for preemption tests.
                except asyncio.CancelledError:
                    self.cancelled.set()
                    raise
            for text in texts:
                yield AgentResponseUpdate(
                    contents=[Content.from_text(text=text)],
                    role="assistant",
                    author_name=name,
                )
            for usage in usage_snapshots:
                yield AgentResponseUpdate(
                    contents=[Content.from_usage(usage, merge_mode="replace")],
                    role="assistant",
                    author_name=name,
                )

        return ResponseStream(_aiter(), finalizer=AgentResponse.from_updates)


def _build_multi_update_workflow_agent(
    texts: Sequence[str], *, gate: asyncio.Event | None = None
) -> tuple[WorkflowAgent, _MultiUpdateWorkflowAgentMock]:
    """Build a ``WorkflowAgent`` whose inner agent streams one update per text in ``texts``."""
    inner = _MultiUpdateWorkflowAgentMock("multi-update-agent", texts, gate=gate)

    @executor
    async def start(messages: list[Message], ctx: WorkflowContext[AgentExecutorRequest]) -> None:
        await ctx.send_message(AgentExecutorRequest(messages=messages, should_respond=True))

    workflow = WorkflowBuilder(name="multi-update-workflow", start_executor=start).add_edge(start, inner).build()
    return WorkflowAgent(workflow=workflow, name="Multi Update Workflow Agent"), inner


@asynccontextmanager
async def _pending_workflow_event(
    handler: AsyncGenerator[Any], started: asyncio.Event
) -> AsyncGenerator[asyncio.Future[Any]]:
    pending = asyncio.ensure_future(anext(handler))
    started_wait = asyncio.ensure_future(started.wait())
    try:
        # Startup uses pytest's test timeout; only preemption has a short deadline.
        await asyncio.wait([pending, started_wait], return_when=asyncio.FIRST_COMPLETED)
        if pending.done():
            pytest.fail(f"Workflow returned before reaching the blocked call: {pending.result()!r}")
        yield pending
    finally:
        started_wait.cancel()
        pending.cancel()
        await asyncio.gather(started_wait, pending, return_exceptions=True)
        await handler.aclose()


def _build_approval_workflow_agent(
    *,
    approval_request_id: str,
    tool_name: str = "delete_file",
    tool_arguments: dict[str, Any] | None = None,
    final_text: str = "done",
) -> tuple[WorkflowAgent, _ToolApprovalWorkflowAgentMock]:
    """Build a ``WorkflowAgent`` whose inner agent emits a tool approval request."""
    mock_agent = _ToolApprovalWorkflowAgentMock(
        name="approval-agent",
        tool_name=tool_name,
        tool_arguments=tool_arguments or {"path": "/tmp/secret.txt"},
        approval_request_ids=[approval_request_id],
        final_text=final_text,
    )

    @executor
    async def start(messages: list[Message], ctx: WorkflowContext[AgentExecutorRequest]) -> None:
        await ctx.send_message(AgentExecutorRequest(messages=messages, should_respond=True))

    workflow = WorkflowBuilder(start_executor=start).add_edge(start, mock_agent).build()
    workflow_agent = WorkflowAgent(workflow=workflow, name="Approval Workflow Agent")
    return workflow_agent, mock_agent


class TestWorkflowAgentHosting:
    """End-to-end HTTP tests for ``ResponsesHostServer`` hosting a ``WorkflowAgent``.

    These tests drive ``_handle_inner_workflow`` through the ASGI stack:
    they exercise checkpoint write/restore (multi-turn) and the
    tool-approval round-trip path, which is the primary differentiator
    relative to the regular agent path.
    """

    @pytest.mark.parametrize("legacy_scopes", [False, True], ids=["scoped", "unscoped"])
    async def test_repeated_executor_usage_is_added_without_response_ids(
        self, legacy_scopes: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        agent = _MultiUpdateWorkflowAgentMock(
            "repeated-agent",
            ["done"],
            usage_snapshots=[
                UsageDetails(input_token_count=100, output_token_count=10, total_token_count=110),
                UsageDetails(input_token_count=250, output_token_count=25, total_token_count=275),
            ],
        )

        @executor
        async def repeat(response: AgentExecutorResponse, ctx: WorkflowContext[AgentExecutorRequest]) -> None:
            if agent.run_count == 1:
                await ctx.send_message(AgentExecutorRequest(messages=[Message("user", "again")], should_respond=True))

        workflow = WorkflowBuilder(start_executor=agent).add_edge(agent, repeat).add_edge(repeat, agent).build()
        without_scopes = patch("agent_framework._workflows._agent._WorkflowUsageScopes.observe", return_value=None)
        with without_scopes if legacy_scopes else nullcontext():
            resp = await _post(_make_server(WorkflowAgent(workflow, id="repeated")), stream=True)

        assert resp.status_code == 200
        if legacy_scopes:
            assert "Workflow usage may be inaccurate" in caplog.text
        completed = _parse_sse_events(resp.text)[-1]["data"]["response"]
        assert agent.run_count == 2
        assert completed["usage"]["input_tokens"] == 500
        assert completed["usage"]["output_tokens"] == 50
        assert completed["usage"]["total_tokens"] == 550

    async def test_nested_workflow_preserves_distinct_usage_scopes(self) -> None:
        first = _MultiUpdateWorkflowAgentMock(
            "first",
            ["first result"],
            usage_snapshots=[
                UsageDetails(input_token_count=100, output_token_count=10),
                UsageDetails(input_token_count=250, output_token_count=25),
            ],
        )
        second = _MultiUpdateWorkflowAgentMock(
            "second",
            ["second result"],
            usage_snapshots=[UsageDetails(input_token_count=50, output_token_count=5)],
        )
        inner_workflow = WorkflowBuilder(start_executor=first).add_edge(first, second).build()
        inner_agent = WorkflowAgent(inner_workflow, name="inner")
        outer_workflow = WorkflowBuilder(start_executor=inner_agent).build()

        resp = await _post(_make_server(WorkflowAgent(outer_workflow, name="outer")), stream=True)

        assert resp.status_code == 200
        completed = _parse_sse_events(resp.text)[-1]["data"]["response"]
        assert completed["usage"]["input_tokens"] == 300
        assert completed["usage"]["output_tokens"] == 30
        assert completed["usage"]["total_tokens"] == 330
        assert "_workflow_usage_scope" not in resp.text

    async def test_nested_workflow_usage_is_added_for_each_run_in_one_invocation(self) -> None:
        inner = _MultiUpdateWorkflowAgentMock(
            "inner",
            ["done"],
            usage_snapshots=[
                UsageDetails(input_token_count=100, output_token_count=10),
                UsageDetails(input_token_count=250, output_token_count=25),
            ],
        )
        nested = WorkflowAgent(WorkflowBuilder(start_executor=inner).build(), name="nested")

        class _RunsTwice(AgentExecutor):
            async def _run_agent_streaming(
                self, ctx: WorkflowContext[Any, AgentResponseUpdate], *, messages: list[Message] | None = None
            ) -> AgentResponse | None:
                await super()._run_agent_streaming(ctx, messages=messages)
                return await super()._run_agent_streaming(ctx, messages=messages)

        outer = WorkflowBuilder(start_executor=_RunsTwice(nested, id="outer-agent")).build()
        resp = await _post(_make_server(WorkflowAgent(outer, name="outer")), stream=True)

        assert resp.status_code == 200
        assert inner.run_count == 2
        completed = _parse_sse_events(resp.text)[-1]["data"]["response"]
        assert (completed["usage"]["input_tokens"], completed["usage"]["output_tokens"]) == (500, 50)

    async def test_replace_usage_from_each_executor_is_summed(self) -> None:
        agent_a = _MultiUpdateWorkflowAgentMock(
            "agent-a",
            ["from a"],
            usage_snapshots=[
                UsageDetails(input_token_count=400, output_token_count=40),
                UsageDetails(input_token_count=1000, output_token_count=100),
            ],
        )
        agent_b = _MultiUpdateWorkflowAgentMock(
            "agent-b",
            ["from b"],
            usage_snapshots=[UsageDetails(input_token_count=50, output_token_count=5)],
        )
        workflow = WorkflowBuilder(start_executor=agent_a).add_edge(agent_a, agent_b).build()

        resp = await _post(_make_server(WorkflowAgent(workflow=workflow, name="Usage Workflow Agent")), stream=True)

        assert resp.status_code == 200
        assert [agent_a.run_count, agent_b.run_count] == [1, 1]
        completed = _parse_sse_events(resp.text)[-1]["data"]["response"]
        assert {key: completed["usage"][key] for key in ("input_tokens", "output_tokens", "total_tokens")} == {
            "input_tokens": 1050,
            "output_tokens": 105,
            "total_tokens": 1155,
        }

    async def test_async_factory_creates_workflow_agent_for_each_request(self) -> None:
        created: list[tuple[WorkflowAgent, _MultiUpdateWorkflowAgentMock]] = []

        async def create_agent() -> WorkflowAgent:
            agent, inner = _build_multi_update_workflow_agent(["hello"])
            created.append((agent, inner))
            return agent

        server = _make_server(create_agent)

        first = await _post(server, input_text="one")
        second = await _post(server, input_text="two")

        assert first.status_code == 200
        assert second.status_code == 200
        assert len(created) == 2
        assert created[0][0].workflow is not created[1][0].workflow
        assert [inner.run_count for _, inner in created] == [1, 1]

    async def test_factory_workflow_restores_checkpoint_for_same_conversation(self) -> None:
        runs: list[MagicMock] = []

        def create_agent() -> WorkflowAgent:
            agent, _ = _build_multi_update_workflow_agent(["hello"])
            run = MagicMock(wraps=agent.run)
            cast(Any, agent).run = run
            runs.append(run)
            return agent

        checkpoint_storage = InMemoryCheckpointStorage()
        checkpoint_provider = MagicMock(spec=CheckpointStoreProvider)
        checkpoint_provider.get_store.return_value = checkpoint_storage
        server = _make_server(create_agent, checkpoint_store_provider=checkpoint_provider)

        first = await _post(server, input_text="one", conversation_id="conversation-1")
        second = await _post(server, input_text="two", conversation_id="conversation-1")

        assert first.status_code == 200
        assert second.status_code == 200
        assert [run.call_count for run in runs] == [1, 2]

    async def test_basic_text_response(self) -> None:
        workflow_agent = _build_text_workflow_agent("hello from workflow")
        server = _make_server(workflow_agent)

        resp = await _post(server, input_text="hi", stream=False)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

        text_found = any(
            part.get("type") == "output_text" and part.get("text") == "hello from workflow"
            for item in body["output"]
            if item["type"] == "message"
            for part in item.get("content", [])
        )
        assert text_found, f"Expected workflow output text in {body['output']}"

    async def test_basic_text_response_streaming(self) -> None:
        workflow_agent = _build_text_workflow_agent("hello stream")
        server = _make_server(workflow_agent)

        resp = await _post(server, input_text="hi", stream=True)
        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)
        assert types[0] == "response.created"
        assert types[-1] == "response.completed"
        assert "response.output_text.delta" in types
        text_done = [e for e in events if e["event"] == "response.output_text.done"]
        assert any(e["data"]["text"] == "hello stream" for e in text_done)

    async def test_cancellation_signal_stops_main_loop_without_completing(self) -> None:
        """Explicit-cancel: the workflow's main loop must break promptly, and the handler must not
        emit a ``response.completed`` terminal for a run it didn't finish (regression for #8564)."""
        workflow_agent, inner = _build_multi_update_workflow_agent(["one", "two", "three"])
        server = _make_server(workflow_agent)
        request = CreateResponse(model="m", input="hi", stream=True)
        context = ResponseContext(response_id="response-1", mode_flags=MagicMock())
        cancellation_signal = asyncio.Event()

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, cancellation_signal),  # pyright: ignore[reportPrivateUsage]
            )
            events: list[Any] = []
            async for event in handler:
                events.append(event)
                if isinstance(event, Mapping) and event.get("type") == "response.output_text.delta":
                    break
            # Cancellation arrives after the first delta, via the explicit /cancel endpoint (both
            # the signal and its cause flag fire together); the loop must not process "two"/"three".
            context.client_cancelled = True
            cancellation_signal.set()
            events.extend([event async for event in handler])

        types = [event.get("type") for event in events if isinstance(event, Mapping)]
        assert types.count("response.output_text.delta") == 1
        assert "response.completed" not in types
        assert types[-1] == "response.output_text.delta"
        assert inner.run_count == 1

    async def test_cancellation_signal_preempts_stuck_workflow_call(self) -> None:
        """Explicit-cancel must interrupt the workflow's inner agent call stuck awaiting a slow
        model/tool response, not merely be checked between already-produced updates."""
        gate = asyncio.Event()  # Never set: simulates a model/tool call that never returns.
        workflow_agent, inner = _build_multi_update_workflow_agent(["too late"], gate=gate)
        server = _make_server(workflow_agent)
        request = CreateResponse(model="m", input="hi", stream=True)
        context = ResponseContext(response_id="response-1", mode_flags=MagicMock())
        cancellation_signal = asyncio.Event()

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, cancellation_signal),  # pyright: ignore[reportPrivateUsage]
            )
            await anext(handler)  # response.created
            await anext(handler)  # response.in_progress

            async with _pending_workflow_event(handler, inner.started) as pending:
                context.client_cancelled = True
                cancellation_signal.set()  # Fires while the inner agent is stuck awaiting `gate`.

                async def _drain() -> list[Any]:
                    events: list[Any] = []
                    try:
                        events.append(await pending)
                    except StopAsyncIteration:
                        return events
                    events.extend([event async for event in handler])
                    return events

                # Bounded well below `gate` never being set: proves cancellation preempted the stuck
                # call instead of only being observed after it (eventually) produced an update.
                events = await asyncio.wait_for(_drain(), timeout=1.0)
                assert inner.cancelled.is_set()

        types = [event.get("type") for event in events if isinstance(event, Mapping)]
        assert "response.output_text.delta" not in types
        assert "response.completed" not in types
        assert inner.run_count == 1

    async def test_shutdown_signal_preempts_stuck_workflow_call(self, tmp_path: Path) -> None:
        """Shutdown must interrupt the workflow's inner agent call stuck awaiting a slow model/tool
        response, not merely be checked between already-produced updates, and must trigger
        ``exit_for_recovery()`` because it actually preempted the loop -- not on natural completion."""
        gate = asyncio.Event()  # Never set: simulates a model/tool call that never returns.
        workflow_agent, inner = _build_multi_update_workflow_agent(["too late"], gate=gate)
        server = _make_server(
            workflow_agent,
            response_store=FileResponseStore(storage_dir=tmp_path),
            options=ResponsesServerOptions(resilient_background=True),
        )
        request = CreateResponse(model="m", input="hi", stream=True)
        context = ResponseContext(response_id="response-1", mode_flags=MagicMock())
        cancellation_signal = asyncio.Event()

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "exit_for_recovery", new=AsyncMock(side_effect=ResponseExitForRecovery())),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, cancellation_signal),  # pyright: ignore[reportPrivateUsage]
            )
            await anext(handler)  # response.created
            await anext(handler)  # response.in_progress

            async with _pending_workflow_event(handler, inner.started) as pending:
                context.shutdown.set()  # Fires while the inner agent is stuck awaiting `gate`.

                # Bounded well below `gate` never being set: proves shutdown preempted the stuck call
                # instead of only being observed after it (eventually) produced an update.
                with pytest.raises(ResponseExitForRecovery):
                    await asyncio.wait_for(pending, timeout=1.0)
                assert inner.cancelled.is_set()

        assert inner.run_count == 1

    async def test_cancellation_signal_set_before_turn_skips_new_input(self) -> None:
        """Explicit-cancel: cancellation set before a continuation turn starts must skip that turn's new
        input entirely, whether caught by the restore-loop's own check or the standalone check
        guarding the start of a brand new workflow run."""
        workflow_agent, inner = _build_multi_update_workflow_agent(["hello"])
        server = _make_server(workflow_agent)

        first = await _post(server, conversation_id="conv-1", stream=False)
        assert first.status_code == 200
        run_count_after_first_turn = inner.run_count
        assert run_count_after_first_turn == 1

        request = CreateResponse(model="m", input="hi again", stream=True)
        context = ResponseContext(response_id="response-2", mode_flags=MagicMock(), conversation_id="conv-1")
        cancellation_signal = asyncio.Event()
        context.client_cancelled = True  # Explicit cancel already present before the turn even starts.
        cancellation_signal.set()

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, cancellation_signal),  # pyright: ignore[reportPrivateUsage]
            )
            events = [event async for event in handler]

        types = [event.get("type") for event in events if isinstance(event, Mapping)]
        assert "response.output_text.delta" not in types
        assert "response.completed" not in types
        assert types[-1] == "response.in_progress"
        # At most the restore-only replay call happened; the new-turn call (which would deliver
        # "hi again") must never fire.
        assert inner.run_count <= run_count_after_first_turn + 1

    async def test_shutdown_signal_set_before_restore_only_triggers_recovery(self, tmp_path: Path) -> None:
        """Shutdown observed while resuming a checkpoint (whether during the restore-only replay or
        the standalone check guarding the start of a brand new workflow run) must trigger
        ``exit_for_recovery()`` -- proving the post-loop ``signalled`` check (not a blind re-check of
        the flag) correctly gates this action so it doesn't also fire on a replay that merely
        finished naturally."""
        workflow_agent, inner = _build_multi_update_workflow_agent(["hello"])
        server = _make_server(
            workflow_agent,
            response_store=FileResponseStore(storage_dir=tmp_path),
            options=ResponsesServerOptions(resilient_background=True),
        )

        first = await _post(server, conversation_id="conv-1", stream=False)
        assert first.status_code == 200
        run_count_after_first_turn = inner.run_count
        assert run_count_after_first_turn == 1

        request = CreateResponse(model="m", input="hi again", stream=True)
        context = ResponseContext(response_id="response-2", mode_flags=MagicMock(), conversation_id="conv-1")
        cancellation_signal = asyncio.Event()
        context.shutdown.set()  # Fires before the continuation turn even starts.

        with (
            patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
            patch.object(ResponseContext, "exit_for_recovery", new=AsyncMock(side_effect=ResponseExitForRecovery())),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, cancellation_signal),  # pyright: ignore[reportPrivateUsage]
            )
            with pytest.raises(ResponseExitForRecovery):
                _ = [event async for event in handler]

        # Only the restore-only replay call may have happened; the new-turn call must never fire.
        assert inner.run_count <= run_count_after_first_turn + 1

    async def test_previous_response_requires_existing_workflow_checkpoint(self) -> None:
        """A previous_response_id naming a scope with no checkpoint must fail loudly rather than
        silently starting a fresh workflow run (which could repeat side effects or misinterpret a
        continuation as a new request)."""
        workflow_agent, inner = _build_multi_update_workflow_agent(["hello"])
        server = _make_server(workflow_agent)
        request = CreateResponse(model="m", input="hi", previous_response_id="response-missing")
        context = ResponseContext(response_id="response-current", mode_flags=MagicMock())

        with patch.object(ResponseContext, "get_input_items", new=AsyncMock(return_value=[])):
            handler = server._handle_response(request, context, asyncio.Event())  # pyright: ignore[reportPrivateUsage]
            events = [event async for event in handler]

        failed_events = [
            event for event in events if isinstance(event, Mapping) and event.get("type") == "response.failed"
        ]
        assert len(failed_events) == 1
        failed_event = cast(Mapping[str, Any], failed_events[0])
        response = cast(Mapping[str, Any], failed_event["response"])
        error = cast(Mapping[str, Any], response["error"])
        assert (
            "Cannot find an existing workflow checkpoint for previous_response_id=response-missing." in error["message"]
        )
        assert inner.run_count == 0

    async def test_non_streaming_emits_mcp_approval_request_and_persists_to_storage(self) -> None:
        workflow_agent, mock_agent = _build_approval_workflow_agent(approval_request_id="apr_wf_ns")
        server = _make_server(workflow_agent)

        resp = await _post(server, stream=False)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"

        approval_items = [it for it in body["output"] if it["type"] == "mcp_approval_request"]
        assert len(approval_items) == 1
        assert approval_items[0]["name"] == "delete_file"
        assert approval_items[0]["server_label"] == "test_server"
        approval_request_id = approval_items[0]["id"]

        # The id surfaced over the wire is generated by the response stream
        # builder; the original approval ``Content`` (carrying the inner
        # ``function_call``) must be persisted under that id so the next
        # turn can reconstruct it.
        loaded = await server._function_approval_storage_provider.get_store(  # pyright: ignore[reportPrivateUsage]
            config=server.config, platform_context=get_request_context()
        ).load_approval_request(approval_request_id)
        assert loaded.type == "function_approval_request"
        assert loaded.function_call is not None
        assert loaded.function_call.name == "delete_file"
        assert mock_agent.run_count == 1

    async def test_streaming_emits_mcp_approval_request_and_persists_to_storage(self) -> None:
        workflow_agent, mock_agent = _build_approval_workflow_agent(approval_request_id="apr_wf_st")
        server = _make_server(workflow_agent)

        resp = await _post(server, stream=True)
        assert resp.status_code == 200

        events = _parse_sse_events(resp.text)
        types = _sse_event_types(events)
        assert types[0] == "response.created"
        assert types[-1] == "response.completed"

        approval_request_id: str | None = None
        for e in events:
            if e["event"] != "response.output_item.added":
                continue
            item: dict[str, Any] = e["data"].get("item") or {}
            if item.get("type") == "mcp_approval_request":
                approval_request_id = item.get("id")
                break
        assert approval_request_id is not None

        loaded = await server._function_approval_storage_provider.get_store(  # pyright: ignore[reportPrivateUsage]
            config=server.config, platform_context=get_request_context()
        ).load_approval_request(approval_request_id)
        assert loaded.type == "function_approval_request"
        assert mock_agent.run_count == 1

    async def test_round_trip_approval_response_resumes_workflow_agent(self) -> None:
        """Two-turn HTTP round-trip:

        Turn 1 emits ``mcp_approval_request`` and writes a workflow
        checkpoint under the response id. Turn 2 sends the
        ``mcp_approval_response`` with ``previous_response_id`` set, so the
        host restores the checkpoint, the WorkflowAgent routes the
        approval response back to the paused inner agent, and the inner
        agent emits the final assistant text.
        """
        workflow_agent, mock_agent = _build_approval_workflow_agent(
            approval_request_id="apr_wf_rt",
            final_text="done with approval",
        )
        server = _make_server(workflow_agent)
        checkpoint_provider = server._checkpoint_storage_provider  # pyright: ignore[reportPrivateUsage]

        with patch.object(checkpoint_provider, "get_store", wraps=checkpoint_provider.get_store) as get_store:
            first = await _post(server, stream=False)
            assert first.status_code == 200
            first_body = first.json()
            first_response_id = first_body["id"]
            approval_items = [it for it in first_body["output"] if it["type"] == "mcp_approval_request"]
            assert len(approval_items) == 1
            approval_request_id = approval_items[0]["id"]
            assert mock_agent.run_count == 1

            second_payload: dict[str, Any] = {
                "model": "test-model",
                "input": [
                    {
                        "type": "mcp_approval_response",
                        "approval_request_id": approval_request_id,
                        "approve": True,
                    }
                ],
                "stream": False,
                "previous_response_id": first_response_id,
            }
            second = await _post_json(server, second_payload)
        assert second.status_code == 200
        second_body = second.json()
        assert second_body["status"] == "completed"
        assert [call.kwargs["context_id"] for call in get_store.call_args_list] == [
            first_response_id,
            second_body["id"],
            first_response_id,
        ]

        # The inner agent must have been resumed (restore replay + new turn).
        # Restore call is a no-op for the mock (no input); the new-turn call
        # delivers the approval response, so run_count grows by at least 1.
        assert mock_agent.run_count >= 2

        # The final assistant text from the resumed inner agent surfaces in
        # the HTTP output.
        text_pieces = [
            part.get("text", "")
            for item in second_body["output"]
            if item["type"] == "message"
            for part in item.get("content", [])
            if part.get("type") == "output_text"
        ]
        assert any("done with approval" in t for t in text_pieces), (
            f"expected resumed workflow output, got {second_body['output']}"
        )

        # The new-turn invocation of the inner agent must have received the
        # approval response routed back through WorkflowAgent.
        approval_responses = [
            c for m in mock_agent.last_run_messages for c in m.contents if c.type == "function_approval_response"
        ]
        assert len(approval_responses) == 1
        assert approval_responses[0].approved is True

    async def test_round_trip_approval_response_streaming(self) -> None:
        """Streaming variant of the round-trip: turn 2 is requested with
        ``stream=true`` and surfaces the resumed text as SSE events."""
        workflow_agent, mock_agent = _build_approval_workflow_agent(
            approval_request_id="apr_wf_rt_st",
            final_text="streamed-done",
        )
        server = _make_server(workflow_agent)

        first = await _post(server, stream=False)
        first_body = first.json()
        first_response_id = first_body["id"]
        approval_request_id = next(it["id"] for it in first_body["output"] if it["type"] == "mcp_approval_request")

        second = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "mcp_approval_response",
                        "approval_request_id": approval_request_id,
                        "approve": True,
                    }
                ],
                "stream": True,
                "previous_response_id": first_response_id,
            },
        )
        assert second.status_code == 200
        events = _parse_sse_events(second.text)
        types = _sse_event_types(events)
        assert types[0] == "response.created"
        assert types[-1] == "response.completed"

        text_done = [e for e in events if e["event"] == "response.output_text.done"]
        assert any("streamed-done" in e["data"]["text"] for e in text_done)
        assert mock_agent.run_count >= 2

    async def test_round_trip_approval_response_rejected(self) -> None:
        """Sending ``approve=False`` must surface as ``approved=False`` to the
        inner agent on resume."""
        workflow_agent, mock_agent = _build_approval_workflow_agent(
            approval_request_id="apr_wf_reject",
            final_text="acknowledged",
        )
        server = _make_server(workflow_agent)

        first = await _post(server, stream=False)
        first_body = first.json()
        first_response_id = first_body["id"]
        approval_request_id = next(it["id"] for it in first_body["output"] if it["type"] == "mcp_approval_request")

        second = await _post_json(
            server,
            {
                "model": "test-model",
                "input": [
                    {
                        "type": "mcp_approval_response",
                        "approval_request_id": approval_request_id,
                        "approve": False,
                    }
                ],
                "stream": False,
                "previous_response_id": first_response_id,
            },
        )
        assert second.status_code == 200

        approval_responses = [
            c for m in mock_agent.last_run_messages for c in m.contents if c.type == "function_approval_response"
        ]
        assert len(approval_responses) == 1
        assert approval_responses[0].approved is False


# endregion


# region Resilient background checkpointing


class TestResilientBackgroundCheckpointing:
    """``ResponseEventStream.checkpoint()`` only persists when its returned event is ``yield``-ed, so
    ``_handle_inner_workflow`` fetches the latest saved workflow checkpoint and yields it after every update
    when resilient_background is enabled.
    """

    async def test_workflow_yields_checkpoint_event_when_resilient_background(self, tmp_path: Path) -> None:
        workflow_agent = _build_text_workflow_agent("hello from workflow")
        server = _make_server(
            workflow_agent,
            response_store=FileResponseStore(storage_dir=tmp_path),
            options=ResponsesServerOptions(resilient_background=True),
        )
        request = CreateResponse(model="m", input="hi", background=True, stream=True, store=True)
        context = ResponseContext(response_id="response-current", mode_flags=MagicMock())

        events = [
            event
            async for event in server._handle_response(  # pyright: ignore[reportPrivateUsage]
                request, context, asyncio.Event()
            )
        ]

        checkpoint_events = [e for e in events if isinstance(e, ResponseCheckpointEvent)]
        assert checkpoint_events, "expected at least one checkpoint event yielded for a resilient background run"

    async def test_signalled_iterator_stamps_items_when_produced(self) -> None:
        """The stamp reflects state as of production, not consumption.

        The driver runs one item ahead: once the consumer holds item k, the wrapped iterator may
        already have resumed and created a checkpoint after it. The stamp taken right after item k
        was produced must not see that later checkpoint.
        """
        checkpoints: list[int] = []

        async def produce() -> AsyncIterator[int]:
            for k in range(1, 4):
                yield k
                # Runs when the iterator is resumed to produce the next item, i.e. after item k
                # was handed over, mirroring the runner checkpointing at the end of a superstep.
                checkpoints.append(k)

        async def stamp() -> int:
            return len(checkpoints)

        seen: list[tuple[int, int, int]] = []
        it = _SignalledIterator(produce(), asyncio.Event(), stamp=stamp)
        async with aclosing(it):
            async for item in it:
                # Give the driver every chance to run ahead before we look at the stamp.
                for _ in range(5):
                    await asyncio.sleep(0)
                seen.append((item, it.stamp, len(checkpoints)))

        assert [(item, stamped) for item, stamped, _ in seen] == [(1, 0), (2, 1), (3, 2)]
        # Consumption-time state had already moved past the stamped one for every item.
        assert all(consumed > stamped for _, stamped, consumed in seen)

    async def test_snapshots_pair_output_with_the_checkpoint_it_follows(self, tmp_path: Path) -> None:
        """Every persisted snapshot must contain exactly the output emitted before it, and the final
        snapshot must carry the full output and the incomplete reason.
        """
        workflow_agent = _build_text_workflow_agent("filtered by workflow", finish_reason="content_filter")
        server = _make_server(
            workflow_agent,
            response_store=FileResponseStore(storage_dir=tmp_path),
            options=ResponsesServerOptions(resilient_background=True),
        )
        request = CreateResponse(model="m", input="hi", background=True, stream=True, store=True)
        context = ResponseContext(response_id="response-current", mode_flags=MagicMock())

        emitted_text = ""
        snapshots: list[tuple[str, dict[str, Any]]] = []
        async for event in server._handle_response(  # pyright: ignore[reportPrivateUsage]
            request, context, asyncio.Event()
        ):
            if isinstance(event, ResponseCheckpointEvent):
                # The event references the live response; copy it as it is at persistence time.
                snapshots.append((emitted_text, copy.deepcopy(dict(event.response))))
            elif isinstance(event, Mapping) and event.get("type") == "response.output_text.delta":
                emitted_text += str(event.get("delta", ""))

        assert emitted_text == "filtered by workflow"
        assert snapshots, "expected the completed workflow to be snapshotted"
        checkpoint_ids: list[str] = []
        for text_before, response in snapshots:
            internal = response["internal_metadata"]
            checkpoint_ids.append(internal[_LATEST_CHECKPOINT_ID_KEY])
            snapshot_text = "".join(
                part["text"]
                for item in response["output"]
                if item["type"] == "message"
                for part in item["content"]
                if part["type"] == "output_text"
            )
            assert snapshot_text == text_before
        assert len(set(checkpoint_ids)) == len(checkpoint_ids), "each checkpoint is snapshotted once"

        # The last snapshot is paired with the workflow's final checkpoint and carries everything.
        final_text, final_response = snapshots[-1]
        assert final_text == "filtered by workflow"
        assert final_response["internal_metadata"][_INCOMPLETE_REASON_KEY] == "content_filter"
        assert final_response["status"] == "in_progress"

    async def test_workflow_recovery_keeps_usage_from_completed_supersteps(self, tmp_path: Path) -> None:
        first = _MultiUpdateWorkflowAgentMock(
            "first",
            ["first result"],
            usage_snapshots=[
                UsageDetails(input_token_count=100, output_token_count=10),
                UsageDetails(input_token_count=250, output_token_count=25),
            ],
        )
        second = _MultiUpdateWorkflowAgentMock(
            "second",
            ["second result"],
            usage_snapshots=[UsageDetails(input_token_count=50, output_token_count=5)],
        )
        workflow = WorkflowBuilder(name="usage-recovery", start_executor=first).add_edge(first, second).build()
        server = _make_server(
            WorkflowAgent(workflow, name="Usage recovery"),
            response_store=FileResponseStore(storage_dir=tmp_path),
            options=ResponsesServerOptions(resilient_background=True),
        )
        request = CreateResponse(model="m", input="hi", background=True, stream=True, store=True)
        context = ResponseContext(response_id="usage-recovery-response", mode_flags=MagicMock())
        handler = cast(
            AsyncGenerator[Any, None],
            server._handle_response(request, context, asyncio.Event()),  # pyright: ignore[reportPrivateUsage]
        )
        snapshot: dict[str, Any] | None = None
        async with aclosing(handler):
            async for event in handler:
                if isinstance(event, ResponseCheckpointEvent):
                    candidate = cast(dict[str, Any], copy.deepcopy(dict(event.response)))
                    texts = [
                        part["text"]
                        for item in candidate["output"]
                        if item["type"] == "message"
                        for part in item["content"]
                        if part["type"] == "output_text"
                    ]
                    if "first result" in texts and "second result" not in texts:
                        snapshot = candidate
                        break
        assert snapshot is not None

        recovered = ResponseContext(response_id=context.response_id, mode_flags=MagicMock())
        recovered.is_recovery = True
        recovered.persisted_response = cast(ResponseObject, snapshot)
        events = [event async for event in server._handle_response(request, recovered, asyncio.Event())]

        completed = events[-1]
        assert isinstance(completed, Mapping)
        assert completed["type"] == "response.completed", _failure_message(events)
        assert completed["response"]["usage"]["input_tokens"] == 300
        assert completed["response"]["usage"]["output_tokens"] == 30
        assert completed["response"]["usage"]["total_tokens"] == 330


# endregion


# region Parallel pre-model reads (_load_request_messages)


class TestParallelRequestReads:
    """Covers the concurrent input/history read helper introduced to remove serial
    latency from the request critical path (overlap, ordering, and no orphaned
    storage reads when one side fails)."""

    @staticmethod
    def _identity_converters(monkeypatch: pytest.MonkeyPatch) -> None:
        async def _passthrough(items: Any, *, approval_storage: Any = None) -> list[Any]:
            del approval_storage
            return list(items)

        monkeypatch.setattr("agent_framework_foundry_hosting._responses._items_to_messages", _passthrough)
        monkeypatch.setattr("agent_framework_foundry_hosting._responses._output_items_to_messages", _passthrough)

    async def test_reads_overlap_and_preserve_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._identity_converters(monkeypatch)
        server = _make_server(_make_agent())
        server._uses_agent_server_history = True  # pyright: ignore[reportPrivateUsage]

        history_msg = Message(role="assistant", contents=[Content.from_text("H")])
        input_msg = Message(role="user", contents=[Content.from_text("I")])

        input_started = asyncio.Event()
        history_started = asyncio.Event()
        release = asyncio.Event()

        async def get_input_items() -> list[Message]:
            input_started.set()
            await release.wait()
            return [input_msg]

        async def get_history() -> list[Message]:
            history_started.set()
            await release.wait()
            return [history_msg]

        context = MagicMock(spec=ResponseContext)
        context.get_input_items = get_input_items
        context.get_history = get_history

        task = asyncio.ensure_future(server._load_request_messages(context, approval_storage=None))  # pyright: ignore[reportPrivateUsage]
        try:
            # Both reads must be in-flight before either is allowed to finish — proves they overlap.
            await asyncio.wait_for(input_started.wait(), timeout=1)
            await asyncio.wait_for(history_started.wait(), timeout=1)
            release.set()
            messages = await asyncio.wait_for(task, timeout=1)
        finally:
            release.set()

        # History precedes input in the assembled model input, and the helper owns the ordering.
        assert messages == [history_msg, input_msg]

    async def test_history_read_skipped_without_agent_server_history(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._identity_converters(monkeypatch)
        server = _make_server(_make_agent())
        server._uses_agent_server_history = False  # pyright: ignore[reportPrivateUsage]

        input_msg = Message(role="user", contents=[Content.from_text("I")])

        async def get_input_items() -> list[Message]:
            return [input_msg]

        context = MagicMock(spec=ResponseContext)
        context.get_input_items = get_input_items
        context.get_history = AsyncMock()

        messages = await server._load_request_messages(context, approval_storage=None)  # pyright: ignore[reportPrivateUsage]

        assert messages == [input_msg]
        context.get_history.assert_not_awaited()

    async def test_failed_read_cancels_and_drains_sibling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._identity_converters(monkeypatch)
        server = _make_server(_make_agent())
        server._uses_agent_server_history = True  # pyright: ignore[reportPrivateUsage]

        sibling_cancelled = asyncio.Event()

        async def get_input_items() -> list[Message]:
            raise RuntimeError("input read boom")

        async def get_history() -> list[Message]:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                sibling_cancelled.set()
                raise
            return []

        context = MagicMock(spec=ResponseContext)
        context.get_input_items = get_input_items
        context.get_history = get_history

        with pytest.raises(RuntimeError, match="input read boom"):
            await asyncio.wait_for(
                server._load_request_messages(context, approval_storage=None),  # pyright: ignore[reportPrivateUsage]
                timeout=2,
            )

        # The still-blocked history read must have been cancelled, not left orphaned.
        await asyncio.wait_for(sibling_cancelled.wait(), timeout=1)

    async def test_session_preparation_failure_cancels_pending_reads(self) -> None:
        """If session preparation fails, the concurrently-launched read must be cancelled and
        drained by `_handle_inner_agent`, not left running as an orphan after the request fails."""
        input_started = asyncio.Event()
        sibling_cancelled = asyncio.Event()

        class _GetFailsOnceReadStarted(SessionStore):
            async def get(self, session_id: str) -> AgentSession | None:
                del session_id
                # Fail session preparation only once the concurrent read is genuinely in-flight,
                # so this proves the handler cancels a running read (not a not-yet-started task).
                await input_started.wait()
                raise RuntimeError("session prep boom")

        server = _make_server(_make_agent(), session_store=_GetFailsOnceReadStarted())
        request = CreateResponse(model="m", input="hi", stream=True)
        # A previous_response_id makes session_load_id non-None so the failing get() is reached.
        request["previous_response_id"] = "resp-x"
        context = ResponseContext(response_id="response-1", mode_flags=MagicMock())

        async def get_input_items(_self: Any) -> list[Any]:
            input_started.set()
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                sibling_cancelled.set()
                raise
            return []

        with (
            patch.object(ResponseContext, "get_input_items", new=get_input_items),
            patch.object(ResponseContext, "get_history", new=AsyncMock(return_value=[])),
        ):
            handler = cast(
                AsyncGenerator[Any, None],
                server._handle_response(request, context, asyncio.Event()),  # pyright: ignore[reportPrivateUsage]
            )

            async def _drain() -> list[Any]:
                return [event async for event in handler]

            events = await asyncio.wait_for(_drain(), timeout=2)

        types = [event.get("type") for event in events if isinstance(event, Mapping)]
        assert types[-1] == "response.failed"
        # The in-flight input read must have been cancelled by the handler's cleanup, not orphaned.
        await asyncio.wait_for(sibling_cancelled.wait(), timeout=1)


# endregion
