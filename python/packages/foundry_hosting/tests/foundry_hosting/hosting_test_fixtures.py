# Copyright (c) Microsoft. All rights reserved.

"""Shared fixtures for Foundry Hosting protocol package tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from unittest.mock import MagicMock

    from agent_framework import Agent, AgentResponseUpdate, AgentSession, Content, Message
    from agent_framework.foundry import FoundryChatClient
    from agent_framework.openai import OpenAIChatClient
    from agent_framework_foundry_hosting_invocations import (
        InvocationsHostServer,
        InvocationsWorkflowHostServer,
    )
    from agent_framework_foundry_hosting_responses import (
        ResponsesHostServer,
        ResponsesRequest,
        ResponsesWorkflowHostServer,
    )
    from azure.ai.projects.models import FileSearchTool, WebSearchTool

    from agent_framework_foundry_hosting import (
        ParsedHostedAgentRequest,
    )


@pytest.fixture
async def live_native_search_server(
    tool_name: str,
) -> AsyncIterator[tuple[ResponsesHostServer, FoundryChatClient, list[str]]]:
    """Create a real search agent and clean up its test-owned file and vector store."""
    from contextlib import AsyncExitStack

    from agent_framework import Agent, tool
    from agent_framework.foundry import FoundryChatClient
    from agent_framework_foundry_hosting_responses import ResponsesHostServer
    from azure.ai.agentserver.responses import InMemoryResponseProvider
    from azure.identity.aio import AzureCliCredential

    async with AsyncExitStack() as resources:
        credential = await resources.enter_async_context(AzureCliCredential())
        client = FoundryChatClient(credential=credential)
        resources.push_async_callback(client.close)
        search_tool: FileSearchTool | WebSearchTool
        if tool_name == "file_search":
            uploaded = await client.client.files.create(
                file=("orchard.txt", b"The Contoso orchard code is CONTOSO-ORCHARD-68142."),
                purpose="assistants",
            )
            resources.push_async_callback(client.client.files.delete, uploaded.id)
            store = await client.client.vector_stores.create(
                name="af-native-search-continuation",
                expires_after={"anchor": "last_active_at", "days": 1},
            )
            resources.push_async_callback(client.client.vector_stores.delete, store.id)
            indexed = await client.client.vector_stores.files.create_and_poll(
                vector_store_id=store.id, file_id=uploaded.id
            )
            assert indexed.status == "completed", indexed
            search_tool = client.get_file_search_tool(vector_store_ids=[store.id])
        else:
            search_tool = client.get_web_search_tool()
        calls: list[str] = []

        @tool
        def confirm_search_answer(answer: str) -> str:
            """Confirm a preceding answer only when the user explicitly requests this function; never search."""
            calls.append(answer)
            return f"CONFIRMED:{answer}"

        agent = Agent(
            client=client,
            instructions=(
                "For a search request, call the requested search tool and answer with its result. "
                "Never call confirm_search_answer unless the user explicitly names that function. "
                "When asked to confirm, call it exactly once and return its exact output without searching again."
            ),
            tools=[search_tool, confirm_search_answer],
        )
        yield ResponsesHostServer(agent, response_store=InMemoryResponseProvider()), client, calls


@pytest.fixture
def response_request_context() -> MagicMock:
    from unittest.mock import AsyncMock, MagicMock

    from azure.ai.agentserver.responses import ResponseContext

    context = MagicMock(spec=ResponseContext)
    context.response_id = "response"
    context.conversation_id = None
    context.client_headers = {}
    context.is_recovery = False
    context.get_input_items = AsyncMock(return_value=[])
    return context


@pytest.fixture
def passthrough_parse_input() -> Callable[[ResponsesRequest], Awaitable[ParsedHostedAgentRequest[Any]]]:
    """Parser that opts in to every role and item type the standard conversion supports."""
    from agent_framework_foundry_hosting import ParsedHostedAgentRequest

    async def parse_input(request: ResponsesRequest) -> ParsedHostedAgentRequest[Any]:
        return ParsedHostedAgentRequest[Any](messages=request.get_input_messages(), options={})

    return parse_input


@pytest.fixture
def approval_session() -> Callable[[Content], AgentSession]:
    from agent_framework import AgentSession
    from agent_framework._tools import _store_pending_approval_requests

    def create(request: Content) -> AgentSession:
        session = AgentSession()
        _store_pending_approval_requests(session, [request])
        return session

    return create


@pytest.fixture
def deferred_approval_agent(
    approval_session: Callable[[Content], AgentSession],
) -> Callable[
    [Sequence[AgentResponseUpdate], bool],
    tuple[MagicMock, list[AgentResponseUpdate], asyncio.Event],
]:
    from unittest.mock import MagicMock

    from agent_framework import AgentResponse, AgentResponseUpdate, Content, ResponseStream, SupportsAgentRun

    def create(
        tail: Sequence[AgentResponseUpdate], repeat: bool
    ) -> tuple[MagicMock, list[AgentResponseUpdate], asyncio.Event]:
        approval = Content.from_function_approval_request(
            "deferred-approval",
            Content.from_function_call("deferred-call", "delete_file", arguments={}, hosted=True),
        )
        updates = [AgentResponseUpdate(role="assistant", contents=[approval]), *tail]
        closed = asyncio.Event()
        agent = MagicMock(spec=SupportsAgentRun)
        agent.id = "deferred-approval-agent"
        agent.name = "Deferred approval agent"
        agent.description = "Produce approval output with observable stream cleanup."
        agent.context_providers = []
        agent.create_session.side_effect = lambda **kwargs: approval_session(approval)

        async def generate() -> AsyncIterator[AgentResponseUpdate]:
            try:
                for update in updates:
                    yield update
                if repeat:
                    empty = AgentResponseUpdate(role="assistant")
                    while True:
                        yield empty
            finally:
                closed.set()

        def run(*args: Any, **kwargs: Any) -> ResponseStream[AgentResponseUpdate, AgentResponse]:
            return ResponseStream(generate(), finalizer=AgentResponse.from_updates)

        agent.run.side_effect = run
        return agent, updates, closed

    return create


@pytest.fixture
def native_approval_agent(request: pytest.FixtureRequest) -> tuple[Agent, list[str], list[list[Message]]]:
    from agent_framework import (
        Agent,
        BaseChatClient,
        ChatOptions,
        ChatResponse,
        ChatResponseUpdate,
        Content,
        FunctionInvocationLayer,
        ResponseStream,
        tool,
    )

    executions: list[str] = []
    calls: list[list[Message]] = []
    fixture_param: Any = getattr(request, "param", ("/safe",))
    with_middleware = isinstance(fixture_param, Mapping) and fixture_param.get("middleware") is True
    with_usage = isinstance(fixture_param, Mapping) and fixture_param.get("usage") is True
    with_service_history = isinstance(fixture_param, Mapping) and fixture_param.get("service_history") is True
    paths: tuple[str, ...] = tuple(fixture_param["paths"]) if isinstance(fixture_param, Mapping) else fixture_param

    @tool(approval_mode="always_require")
    def delete_file(path: str) -> str:
        """Record a protected operation without accessing the filesystem."""
        executions.append(path)
        return "deleted"

    class ApprovalClient(FunctionInvocationLayer[ChatOptions], BaseChatClient[ChatOptions]):
        # Service-managed history requires a storing client that returns a service continuation ID.
        STORES_BY_DEFAULT = with_service_history

        def _inner_get_response(
            self, *, messages: Sequence[Message], stream: bool, options: Mapping[str, Any], **kwargs: Any
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            calls.append(list(messages))
            contents = (
                [
                    Content.from_function_call(
                        f"provider-call-{index}" if index else "provider-call",
                        "delete_file",
                        arguments={"path": path},
                        id=f"native-call-{index}" if index else "native-call",
                    )
                    for index, path in enumerate(paths)
                ]
                if len(calls) == 1
                else [Content.from_text("done")]
            )

            async def updates() -> AsyncIterator[ChatResponseUpdate]:
                yield ChatResponseUpdate(
                    role="assistant",
                    contents=contents,
                    conversation_id=f"resp_service_{len(calls)}" if with_service_history else None,
                )
                if with_usage:
                    yield ChatResponseUpdate(
                        contents=[
                            Content.from_usage({"input_token_count": 10 * len(calls), "output_token_count": len(calls)})
                        ]
                    )

            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

    middleware = None
    if with_middleware:
        from agent_framework import ToolApprovalMiddleware

        middleware = [ToolApprovalMiddleware()]
    return Agent[ChatOptions](client=ApprovalClient(), tools=[delete_file], middleware=middleware), executions, calls


@pytest.fixture
def native_mixed_approval_agent() -> tuple[Agent, list[str], list[list[Message]]]:
    from agent_framework import (
        Agent,
        BaseChatClient,
        ChatOptions,
        ChatResponse,
        ChatResponseUpdate,
        Content,
        FunctionInvocationLayer,
        FunctionTool,
        ResponseStream,
        tool,
    )

    executions: list[str] = []
    calls: list[list[Message]] = []

    @tool(approval_mode="always_require")
    def delete_file(path: str) -> str:
        """Record a protected operation without accessing the filesystem."""
        executions.append(path)
        return "deleted"

    class MixedClient(FunctionInvocationLayer[ChatOptions], BaseChatClient[ChatOptions]):
        def _inner_get_response(
            self, *, messages: Sequence[Message], stream: bool, options: Mapping[str, Any], **kwargs: Any
        ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
            calls.append(list(messages))
            contents = (
                [
                    Content.from_function_call(
                        "approval-call", "delete_file", arguments={"path": "/safe"}, id="approval-occurrence"
                    ),
                    Content.from_function_call("host-a", "host_tool", arguments={}, id="host-occurrence-a"),
                    Content.from_function_call("host-b", "host_tool", arguments={}, id="host-occurrence-b"),
                ]
                if len(calls) == 1
                else [Content.from_text("done")]
            )

            async def updates() -> AsyncIterator[ChatResponseUpdate]:
                yield ChatResponseUpdate(role="assistant", contents=contents)

            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

    host_tool = FunctionTool(name="host_tool", func=None, description="Executed by the caller")
    return Agent[ChatOptions](client=MixedClient(), tools=[delete_file, host_tool]), executions, calls


@pytest.fixture
async def hosted_approval_client(
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[OpenAIChatClient, list[dict[str, Any]]]]:
    from importlib import import_module

    from agent_framework.openai import OpenAIChatClient, OpenAIChatOptions
    from openai import AsyncOpenAI, DefaultAsyncHttpxClient

    calls: list[dict[str, Any]] = []
    fail_after_approval = getattr(request, "param", None) == "failure_after_approval"
    # OpenAI supports both httpx and httpx2; match the SDK-selected transport.
    sdk_httpx = import_module(DefaultAsyncHttpxClient.__mro__[1].__module__.partition(".")[0])

    def respond(request: Any) -> Any:
        assert request.method == "POST"
        assert request.url.path == "/v1/responses"
        payload = json.loads(request.content)
        calls.append(payload)
        stored = payload.get("store", True)
        response: dict[str, Any] = {
            "id": f"resp_hosted_{len(calls)}",
            "object": "response",
            "created_at": 1_700_000_000,
            "model": "test-model",
            "status": "in_progress",
            "output": [],
            "error": None,
            "incomplete_details": None,
            "instructions": None,
            "metadata": {},
            "parallel_tool_calls": False,
            "temperature": 1.0,
            "tool_choice": "auto",
            "tools": [],
            "top_p": 1.0,
            "usage": None,
            "store": stored,
            "background": False,
            "conversation": {"id": "conv_hosted"} if stored else None,
        }
        output: list[dict[str, Any]] = (
            [
                {
                    "type": "mcp_approval_request",
                    "id": "provider-approval",
                    "arguments": '{"path": "/safe"}',
                    "name": "delete_file",
                    "server_label": "hosted-tools",
                }
            ]
            if len(calls) == 1
            else [
                {
                    "type": "message",
                    "id": f"msg_hosted_{len(calls)}",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "done", "annotations": [], "logprobs": []}],
                }
            ]
        )
        events: list[dict[str, Any]] = [
            {"type": "response.created", "response": response},
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {**output[0], "content": []} if output[0]["type"] == "message" else output[0],
            },
        ]
        if output[0]["type"] == "message":
            events.append({
                "type": "response.output_text.delta",
                "item_id": output[0]["id"],
                "output_index": 0,
                "content_index": 0,
                "delta": "done",
                "logprobs": [],
            })
        if fail_after_approval and len(calls) == 1:
            events.append({"type": "error", "code": "server_error", "message": "provider failed", "param": None})
        else:
            events.append({"type": "response.output_item.done", "output_index": 0, "item": output[0]})
            events.append({
                "type": "response.completed",
                "response": {**response, "status": "completed", "output": output},
            })
        for index, event in enumerate(events):
            event["sequence_number"] = index
        body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        return sdk_httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body + "data: [DONE]\n\n")

    async with AsyncOpenAI(
        api_key="test-key",
        base_url="https://provider.test/v1",
        max_retries=0,
        http_client=DefaultAsyncHttpxClient(transport=sdk_httpx.MockTransport(respond)),
    ) as api_client:
        yield OpenAIChatClient[OpenAIChatOptions](model="test-model", async_client=api_client), calls


@pytest.fixture(autouse=True)
def disable_agentserver_external_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep package regressions offline, including SDK resource detection and exporters."""
    monkeypatch.setattr("azure.ai.agentserver.core._tracing._configure_tracing", lambda **kwargs: None)


@pytest.fixture
def hosted_store_resources(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[MagicMock, MagicMock]]:
    """Select the hosted state-store backend with a fake credential and HTTP session."""
    from unittest.mock import AsyncMock, MagicMock, patch

    monkeypatch.setenv("FOUNDRY_HOSTING_ENVIRONMENT", "1")
    credential = MagicMock(close=AsyncMock())
    session = MagicMock(close=AsyncMock())
    with (
        patch("azure.identity.aio.DefaultAzureCredential", return_value=credential),
        patch("aiohttp.ClientSession", return_value=session),
    ):
        yield credential, session


@pytest.fixture(autouse=True)
def isolate_local_agentserver_state_root(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Give each test attempt an independent local AgentServer state root."""
    # pytest-retry bypasses the report hooks needed by tmp_path's teardown bookkeeping.
    with TemporaryDirectory(prefix="agentserver-test-") as directory:
        monkeypatch.setenv("AGENTSERVER_STATE_ROOT", str(Path(directory) / "agentserver-state"))
        yield


@pytest.fixture(
    params=[
        "ResponsesHostServer",
        "ResponsesWorkflowHostServer",
        "InvocationsHostServer",
        "InvocationsWorkflowHostServer",
    ]
)
def host_type(
    request: pytest.FixtureRequest,
) -> type[ResponsesHostServer | ResponsesWorkflowHostServer | InvocationsHostServer | InvocationsWorkflowHostServer]:
    from agent_framework_foundry_hosting_invocations import (
        InvocationsHostServer,
        InvocationsWorkflowHostServer,
    )
    from agent_framework_foundry_hosting_responses import (
        ResponsesHostServer,
        ResponsesWorkflowHostServer,
    )

    hosts: dict[
        str,
        type[ResponsesHostServer | ResponsesWorkflowHostServer | InvocationsHostServer | InvocationsWorkflowHostServer],
    ] = {
        "ResponsesHostServer": ResponsesHostServer,
        "ResponsesWorkflowHostServer": ResponsesWorkflowHostServer,
        "InvocationsHostServer": InvocationsHostServer,
        "InvocationsWorkflowHostServer": InvocationsWorkflowHostServer,
    }
    return hosts[request.param]


@pytest.fixture
def host_constructor(
    host_type: type[
        ResponsesHostServer | ResponsesWorkflowHostServer | InvocationsHostServer | InvocationsWorkflowHostServer
    ],
) -> partial[Any]:
    settings: dict[str, Any]
    if "Workflow" in host_type.__name__:
        settings = {
            "workflow": lambda request: pytest.fail("Construction must not invoke the workflow factory."),
            "parse_input": lambda request: pytest.fail("Construction must not invoke the parser."),
        }
    else:
        settings = {"agent": lambda request: pytest.fail("Construction must not invoke the agent factory.")}
    return partial(host_type, **settings)
