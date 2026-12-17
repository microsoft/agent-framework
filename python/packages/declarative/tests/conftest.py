# Copyright (c) Microsoft. All rights reserved.

"""Pytest configuration for declarative tests."""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_framework import (
    BaseChatClient,
    ChatOptions,
    ChatResponse,
    ChatResponseUpdate,
    FunctionInvocationLayer,
    FunctionTool,
    Message,
    ResponseStream,
    _feature_stage,
)
from pydantic import BaseModel, field_validator

if TYPE_CHECKING:
    import httpx2 as httpx
    from mcp.server import Server

# Skip all tests in this directory on Python 3.14+ because powerfx doesn't support it yet
if sys.version_info >= (3, 14):
    collect_ignore_glob = ["test_*.py"]


class _FunctionCallingTestClient(FunctionInvocationLayer[ChatOptions], BaseChatClient[ChatOptions]):
    """Minimal client that exercises the real function-invocation layer."""

    def __init__(self) -> None:
        super().__init__()
        self.responses: list[ChatResponse] = []

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse] | ResponseStream[ChatResponseUpdate, ChatResponse]:
        if stream:
            raise AssertionError("Streaming is not supported by this test client.")

        async def get_response() -> ChatResponse:
            return self.responses.pop(0)

        return get_response()


@pytest.fixture
def function_call_client() -> _FunctionCallingTestClient:
    """Create a client backed by the framework function-invocation layer."""
    return _FunctionCallingTestClient()


@pytest.fixture(params=[False, True], ids=["sync", "async"])
def validated_function_tool(request: pytest.FixtureRequest) -> tuple[FunctionTool, list[str], list[Any]]:
    class Arguments(BaseModel):
        value: str

        @field_validator("value")
        @classmethod
        def validate_value(cls, value: str) -> str:
            value = value.strip()
            if value not in {"allowed", "fail"}:
                raise ValueError("Value is not allowed")
            return value

    calls: list[str] = []
    parsed_results: list[Any] = []

    def execute(value: str) -> dict[str, str]:
        calls.append(value)
        if value == "fail":
            raise ValueError("Tool execution failed")
        return {"value": value}

    async def execute_async(value: str) -> dict[str, str]:
        return execute(value)

    def parse_result(result: Any) -> str:
        parsed_results.append(result)
        return "parsed result"

    registered_tool = FunctionTool(
        name="validated_tool",
        description="Validate inputs before executing.",
        func=execute_async if request.param else execute,
        input_model=Arguments,
        result_parser=parse_result,
    )
    return registered_tool, calls, parsed_results


@pytest.fixture
def fresh_feature_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate once-per-feature warnings from other tests."""
    monkeypatch.setattr(_feature_stage, "_WARNED_FEATURES", set())


def pytest_configure() -> None:
    """Ensure the declarative test directory is on sys.path so helper modules can be imported by name."""
    test_dir = str(Path(__file__).resolve().parent / "declarative")
    if test_dir not in sys.path:
        sys.path.insert(0, test_dir)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip all declarative tests on Python 3.14+ due to powerfx incompatibility."""
    if sys.version_info >= (3, 14):
        skip_marker = pytest.mark.skip(reason="powerfx does not support Python 3.14+")
        for item in items:
            if "declarative" in str(item.fspath):
                item.add_marker(skip_marker)


@pytest.fixture
def mcp_tool_factory() -> Callable[[], MagicMock]:
    from agent_framework import Content, MCPStreamableHTTPTool
    from mcp import types

    def create() -> MagicMock:
        tool = MagicMock(spec=MCPStreamableHTTPTool)
        tool.connect = AsyncMock()
        tool.close = AsyncMock()
        tool.call_tool = AsyncMock(return_value=[Content.from_text("ok")])
        tool._require_connection.return_value.list_tools_page = AsyncMock(return_value=types.ListToolsResult(tools=[]))
        return tool

    return create


@pytest.fixture
def mcp_tool(mcp_tool_factory: Callable[[], MagicMock]) -> MagicMock:
    return mcp_tool_factory()


@pytest.fixture
def mcp_tool_constructor(mcp_tool: MagicMock, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    import agent_framework

    constructor = MagicMock(return_value=mcp_tool)
    monkeypatch.setattr(agent_framework, "MCPStreamableHTTPTool", constructor)
    return constructor


@pytest.fixture
def stateful_mcp_server(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Server[Any], dict[str, list[str]], list[httpx.AsyncClient]]:
    import httpx2 as httpx
    from mcp import types
    from mcp.server import Server, ServerRequestContext
    from mcp.shared.exceptions import MCPError
    from starlette.requests import Request

    histories: dict[str, list[str]] = {}
    clients: list[httpx.AsyncClient] = []
    client_type = httpx.AsyncClient

    async def reject_discovery(ctx: ServerRequestContext, params: types.RequestParams) -> types.DiscoverResult:
        # Force the stateful handshake, not the modern stateless HTTP protocol.
        raise MCPError(-32601, "Method not found")

    async def list_tools(
        ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        assert isinstance(ctx.request, Request)
        histories.setdefault(ctx.request.headers["mcp-session-id"], [])
        return types.ListToolsResult(
            tools=[types.Tool(name="remember", input_schema={"type": "object", "properties": {}})]
        )

    async def call_tool(ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
        assert isinstance(ctx.request, Request)
        history = histories[ctx.request.headers["mcp-session-id"]]
        history.append("marker")
        return types.CallToolResult(content=[types.TextContent(type="text", text=str(len(history)))])

    server: Server[Any] = Server("invocation-isolation", on_list_tools=list_tools, on_call_tool=call_tool)
    server.add_request_handler("server/discover", types.RequestParams, reject_discovery)
    app = server.streamable_http_app(json_response=True)

    def create_client(**kwargs: Any) -> httpx.AsyncClient:
        client = client_type(transport=httpx.ASGITransport(app=app), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", create_client)
    return server, histories, clients
