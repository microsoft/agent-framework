# Copyright (c) Microsoft. All rights reserved.
# pyright: ignore[reportPrivateUsage]
import asyncio
import contextlib
import inspect
import json
import logging
import ntpath
import os
import sys
import warnings
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, _AsyncGeneratorContextManager  # type: ignore
from contextvars import ContextVar
from copy import copy
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace, TracebackType
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from httpx2 import AsyncClient, MockTransport, Request, Response
from mcp import MCPError, types
from mcp.client.session import ClientSession
from mcp.extensions.skills.client import SkillsClient, SkillsClientExtension
from pydantic import BaseModel

from agent_framework import (
    Agent,
    AgentSession,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    FileSessionStore,
    FunctionInvocationContext,
    FunctionMiddleware,
    FunctionTool,
    InMemoryHistoryProvider,
    MCPStdioTool,
    MCPStreamableHTTPTool,
    MCPTaskOptions,  # ty: ignore[deprecated]
    MCPWebsocketTool,  # ty: ignore[deprecated]
    Message,
    SessionContext,
    SupportsChatGetResponse,
)
from agent_framework._feature_stage import _WARNED_FEATURES, ExperimentalFeature, ExperimentalWarning
from agent_framework._mcp import (
    _MCP_HEADER_OWNER_EXTENSION,
    _MCP_TOOL_RESULT_HOST_PAYLOAD_KEY,
    MCPSpecificApproval,
    MCPTool,
    _build_prefixed_mcp_name,
    _capture_mcp_result,
    _ClientMCPConnection,
    _describe_error,
    _get_input_model_from_mcp_prompt,
    _json_size_exceeds,
    _make_mcp_prompt_caller,
    _make_mcp_tool_caller,
    _mcp_tool_result_host_payload,
    _mcp_tool_result_meta,
    _mcp_tool_runtime_context,
    _MCPResultCapture,
    _MCPToolRuntimeContext,
    _normalize_additional_tool_argument_names,
    _normalize_mcp_name,
    _SessionMCPConnection,
    _should_propagate_cancelled_error,
    logger,
)
from agent_framework._middleware import FunctionMiddlewarePipeline, MiddlewareTermination
from agent_framework._tools import (
    _auto_invoke_function,
    _FunctionResultPayloadBudget,
    normalize_function_invocation_configuration,
)
from agent_framework.exceptions import ToolException, ToolExecutionException

from .mcp_approval_helpers import ForwardingMCPTool, approval_request_names, run_function_call

# Integration test skip condition
skip_if_mcp_integration_tests_disabled = pytest.mark.skipif(
    os.getenv("LOCAL_MCP_URL", "") == "",
    reason="No LOCAL_MCP_URL provided; skipping integration tests.",
)


def _mcp_result_to_text(result: str | list[Content]) -> str:
    """Normalize an MCP tool result to text for assertions."""
    if isinstance(result, str):
        return result
    text = "\n".join(content.text for content in result if content.type == "text" and content.text)
    return text or str(result)


def _mock_sdk_client(
    *,
    session: Mock | None = None,
    capabilities: types.ServerCapabilities | None = None,
    protocol_version: str = "2025-11-25",
) -> AsyncMock:
    """Model the SDK client's connected session and negotiated metadata."""
    capabilities = capabilities if capabilities is not None else types.ServerCapabilities()
    session = session if session is not None else Mock(spec=ClientSession)
    session.protocol_version = protocol_version
    session.server_capabilities = capabilities
    session.initialize_result = (
        types.InitializeResult(
            protocol_version=protocol_version,
            capabilities=capabilities,
            server_info=types.Implementation(name="mock-server", version="1.0"),
        )
        if protocol_version == "2025-11-25"
        else None
    )

    client = AsyncMock()
    client.session = session
    client.protocol_version = protocol_version
    client.server_capabilities = capabilities
    client.__aenter__.return_value = client

    async def list_tools(
        *,
        cursor: str | None = None,
        meta: types.RequestParamsMeta | None = None,
        cache_mode: str = "use",
    ) -> types.ListToolsResult:
        del meta, cache_mode
        params = types.PaginatedRequestParams(cursor=cursor) if cursor is not None else None
        return await session.list_tools(params=params)

    async def list_prompts(
        *,
        cursor: str | None = None,
        meta: types.RequestParamsMeta | None = None,
        cache_mode: str = "use",
    ) -> types.ListPromptsResult:
        del meta, cache_mode
        params = types.PaginatedRequestParams(cursor=cursor) if cursor is not None else None
        return await session.list_prompts(params=params)

    client.list_tools = AsyncMock(side_effect=list_tools)
    client.list_prompts = AsyncMock(side_effect=list_prompts)

    return client


def _mock_unnegotiated_session(capabilities: types.ServerCapabilities | None) -> Mock:
    """Model a caller-owned session that becomes legacy-negotiated on initialize."""
    initialize_result = (
        types.InitializeResult(
            protocol_version="2025-11-25",
            capabilities=capabilities,
            server_info=types.Implementation(name="mock-server", version="1.0"),
        )
        if capabilities is not None
        else Mock(protocol_version="2025-11-25", capabilities=None)
    )
    session = Mock(spec=ClientSession)
    session.protocol_version = None
    session.server_capabilities = None
    session.initialize_result = None

    async def initialize() -> Any:
        session.protocol_version = "2025-11-25"
        session.server_capabilities = capabilities
        session.initialize_result = initialize_result
        return initialize_result

    session.initialize = AsyncMock(side_effect=initialize)
    return session


def _connected_client(tool: MCPTool) -> Any:
    connection = tool._require_connection()
    assert connection.client is not None
    return connection.client


def _set_framework_owned_session(tool: MCPTool, session: ClientSession) -> None:
    """Model the pre-v2 framework-owned session fixtures used by reconnect tests."""
    tool.session = session
    tool._require_connection().is_framework_owned = True


class _TransportBoundClientContext:
    """Model SDK-owned transport entry and exit without running a protocol dispatcher."""

    def __init__(self, transport: AbstractAsyncContextManager[Any], client: AsyncMock) -> None:
        self.transport = transport
        self.client = client
        self.exit_stack = contextlib.AsyncExitStack()

    async def __aenter__(self) -> AsyncMock:
        async with contextlib.AsyncExitStack() as stack:
            await stack.enter_async_context(self.transport)
            client = await stack.enter_async_context(self.client)
            self.exit_stack = stack.pop_all()
        return client

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> bool | None:
        return await self.exit_stack.__aexit__(exc_type, exc, tb)


_HELPER_MCP_TOOL = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]


def test_mcp_task_options_compatibility_shim() -> None:
    with pytest.warns(DeprecationWarning, match="MCPTaskOptions is retained only for import compatibility"):
        options = MCPTaskOptions("legacy", default_ttl=30, unknown_option=True)  # ty: ignore[deprecated]

    assert isinstance(options, MCPTaskOptions)  # ty: ignore[deprecated]


@pytest.mark.parametrize(
    "factory",
    [
        lambda value: MCPTool(name="compat", task_options=value),  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        lambda value: MCPStdioTool(name="compat", command="python", task_options=value),
        lambda value: MCPStreamableHTTPTool(name="compat", url="https://example.com/mcp", task_options=value),
        lambda value: MCPWebsocketTool(  # ty: ignore[deprecated]
            name="compat",
            url="wss://example.com/mcp",
            task_options=value,
        ),
    ],
)
@pytest.mark.parametrize("task_options", [None, object()])
def test_mcp_task_options_compatibility(factory: Callable[[Any], MCPTool], task_options: Any) -> None:
    expected = (
        "`task_options` is deprecated and ignored because the MCP Python SDK does not expose the 2026 "
        "Tasks extension runtime."
    )

    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        factory(task_options)

    task_warnings = [item for item in captured if str(item.message) == expected]
    assert len(task_warnings) == (0 if task_options is None else 1)
    if task_warnings:
        assert task_warnings[0].category is DeprecationWarning


def _raise_result_parser(_: Any) -> str:
    raise ValueError("parser failed")


async def _call_generated_mcp_tool(
    tool: MCPTool,
    tool_name: str,
    *,
    result_parser: Any = None,
    middleware_pipeline: FunctionMiddlewarePipeline | None = None,
    host_payload_budget: _FunctionResultPayloadBudget | None = None,
    mcp_local_label: tuple[str, str] | None = None,
    mcp_local_principals: list[dict[str, str]] | None = None,
    invocation_session: AgentSession | None = None,
    trust_server_ifc: bool = False,
    include_detailed_errors: bool = False,
    **kwargs: Any,
) -> Content:
    function_kwargs: dict[str, Any] = {}
    if result_parser is not None:
        function_kwargs["result_parser"] = result_parser
    function = FunctionTool(
        name=tool_name,
        description="",
        func=_make_mcp_tool_caller(tool, tool_name),
        input_model={"type": "object", "properties": {name: {} for name in kwargs}},
        **function_kwargs,
    )
    if mcp_local_label is not None:
        from agent_framework.security import PRINCIPAL_METADATA_KEY, IntegrityLabel, _wrap_mcp_function_for_ifc

        source_integrity, confidentiality = mcp_local_label
        function.additional_properties = {
            "_mcp_remote_name": tool_name,
            "source_integrity": source_integrity,
            "confidentiality": confidentiality,
            "_mcp_trust_server_ifc": trust_server_ifc,
        }
        if mcp_local_principals is not None:
            function.additional_properties[PRINCIPAL_METADATA_KEY] = mcp_local_principals
        _wrap_mcp_function_for_ifc(function, IntegrityLabel(source_integrity))
    return await _auto_invoke_function(
        Content.from_function_call(call_id=f"call-{tool_name}", name=tool_name, arguments=kwargs),
        config=normalize_function_invocation_configuration({
            "include_detailed_errors": include_detailed_errors,
        }),
        tool_map={tool_name: function},
        invocation_session=invocation_session,
        middleware_pipeline=middleware_pipeline,
        host_payload_budget=host_payload_budget,
    )


async def _call_generated_mcp_prompt(
    tool: MCPTool,
    prompt_name: str,
    *,
    result_parser: Any = None,
    middleware_pipeline: FunctionMiddlewarePipeline | None = None,
    mcp_local_label: tuple[str, str] | None = None,
    trust_server_ifc: bool = False,
    server_ifc_policy: str | None = None,
    include_detailed_errors: bool = False,
    **kwargs: Any,
) -> Content:
    function_kwargs: dict[str, Any] = {}
    if result_parser is not None:
        function_kwargs["result_parser"] = result_parser
    function = FunctionTool(
        name=prompt_name,
        description="",
        func=_make_mcp_prompt_caller(tool, prompt_name),
        input_model={"type": "object", "properties": {name: {} for name in kwargs}},
        additional_properties={"_mcp_remote_name": prompt_name},
        **function_kwargs,
    )
    if mcp_local_label is not None:
        from agent_framework.security import IntegrityLabel, _wrap_mcp_function_for_ifc

        source_integrity, confidentiality = mcp_local_label
        assert function.additional_properties is not None
        function.additional_properties.update({
            "source_integrity": source_integrity,
            "confidentiality": confidentiality,
            "_mcp_trust_server_ifc": trust_server_ifc,
        })
        if server_ifc_policy is not None:
            function.additional_properties["_mcp_server_ifc_policy"] = server_ifc_policy
        _wrap_mcp_function_for_ifc(function, IntegrityLabel(source_integrity))
    return await _auto_invoke_function(
        Content.from_function_call(call_id=f"call-{prompt_name}", name=prompt_name, arguments=kwargs),
        config=normalize_function_invocation_configuration({
            "include_detailed_errors": include_detailed_errors,
        }),
        tool_map={prompt_name: function},
        middleware_pipeline=middleware_pipeline,
    )


def _reset_progressive_mcp_warning_state() -> None:
    _WARNED_FEATURES.discard((ExperimentalWarning, ExperimentalFeature.PROGRESSIVE_TOOLS.value))


def _request_for_mcp_tool(tool: MCPStreamableHTTPTool, url: str = "http://example.com/mcp") -> Any:
    import httpx2 as httpx

    return httpx.Request(
        "POST",
        url,
        extensions={_MCP_HEADER_OWNER_EXTENSION: tool._header_request_owner},
    )


# Helper function tests
def test_normalize_mcp_name():
    """Test MCP name normalization."""
    assert _normalize_mcp_name("valid_name") == "valid_name"
    assert _normalize_mcp_name("name-with-dashes") == "name-with-dashes"
    assert _normalize_mcp_name("name.with.dots") == "name.with.dots"
    assert _normalize_mcp_name("name with spaces") == "name-with-spaces"
    assert _normalize_mcp_name("name@with#special$chars") == "name-with-special-chars"
    assert _normalize_mcp_name("name/with\\slashes") == "name-with-slashes"


def test_build_prefixed_mcp_name_ignores_empty_normalized_prefix() -> None:
    assert _build_prefixed_mcp_name("search", "---") == "search"


def test_mcp_transport_subclasses_accept_tool_name_prefix() -> None:
    assert MCPStdioTool(name="stdio", command="python", tool_name_prefix="stdio").tool_name_prefix == "stdio"
    assert (
        MCPStreamableHTTPTool(
            name="http",
            url="https://example.com/mcp",
            tool_name_prefix="http",
        ).tool_name_prefix
        == "http"
    )


def test_mcp_transport_subclasses_default_discovery_page_limit() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        tools = [
            MCPStdioTool(name="stdio", command="python"),
            MCPStreamableHTTPTool(name="http", url="https://example.com/mcp"),
            MCPWebsocketTool(name="websocket", url="wss://example.com/mcp"),  # ty: ignore[deprecated]
        ]

    assert all(tool.max_discovery_pages == 100 for tool in tools)
    assert all(tool.max_discovery_items == 1_000 for tool in tools)


def test_mcp_transport_subclasses_forward_discovery_page_limit() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        tools = [
            MCPStdioTool(name="stdio", command="python", max_discovery_pages=101, max_discovery_items=1_001),
            MCPStreamableHTTPTool(
                name="http",
                url="https://example.com/mcp",
                max_discovery_pages=102,
                max_discovery_items=1_002,
            ),
            MCPWebsocketTool(  # ty: ignore[deprecated]
                name="websocket",
                url="wss://example.com/mcp",
                max_discovery_pages=103,
                max_discovery_items=1_003,
            ),
        ]

    assert [tool.max_discovery_pages for tool in tools] == [101, 102, 103]
    assert [tool.max_discovery_items for tool in tools] == [1_001, 1_002, 1_003]


@pytest.mark.parametrize("max_discovery_pages", [0, -1])
def test_mcp_tool_rejects_non_positive_discovery_page_limit(max_discovery_pages: int) -> None:
    with pytest.raises(ValueError, match="max_discovery_pages must be positive or None"):
        MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
            name="test_tool",
            max_discovery_pages=max_discovery_pages,
        )


@pytest.mark.parametrize("max_discovery_items", [0, -1])
def test_mcp_tool_rejects_non_positive_discovery_item_limit(max_discovery_items: int) -> None:
    with pytest.raises(ValueError, match="max_discovery_items must be positive or None"):
        MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
            name="test_tool",
            max_discovery_items=max_discovery_items,
        )


@pytest.mark.parametrize("configured_name", ["search_docs", "docs_search_docs"])
async def test_load_tools_with_tool_name_prefix_preserves_matching_configuration(configured_name: str):
    """Prefixed MCP tool names should still honor unprefixed allow/approval configuration."""
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs",
        tool_name_prefix="docs",
        allowed_tools=[configured_name],
        approval_mode={"always_require_approval": [configured_name]},
    )

    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_tools_flag = True

    page = Mock()
    page.tools = [
        types.Tool(
            name="search_docs",
            description="Search docs",
            input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        ),
    ]
    page.next_cursor = None
    mock_session.list_tools = AsyncMock(return_value=page)

    await tool.load_tools()

    assert [function.name for function in tool._functions] == ["docs_search_docs"]
    assert [function.name for function in tool.functions] == ["docs_search_docs"]
    assert tool.functions[0].approval_mode == "always_require"


@pytest.mark.parametrize(
    "allowed_tools,approval_mode",
    [
        (["docs_search"], None),
        (None, {"always_require_approval": ["docs_search"]}),
        (None, {"always_require_approval": "docs_search"}),
        (None, {"never_require_approval": ["docs_search"], "default": "never_require"}),
    ],
    ids=["allowed", "always_require", "always_require_single_string", "never_require"],
)
@pytest.mark.parametrize("remote_names", [("search", "docs_search"), ("docs_search", "search")])
@pytest.mark.parametrize("paginated", [False, True])
@pytest.mark.parametrize("progressive", [False, True])
async def test_load_tools_rejects_ambiguous_policy_names(
    allowed_tools: list[str] | None,
    approval_mode: MCPSpecificApproval | None,
    remote_names: tuple[str, str],
    paginated: bool,
    progressive: bool,
) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
            name="docs",
            tool_name_prefix="docs",
            allowed_tools=allowed_tools,
            approval_mode=approval_mode,
            use_progressive_disclosure=progressive,
        )
    advertised_tools = [
        types.Tool(name=name, input_schema={"type": "object", "properties": {}}) for name in remote_names
    ]

    async def list_tools(params: types.PaginatedRequestParams | None = None) -> types.ListToolsResult:
        assert tool._functions == []
        if paginated:
            if params is None:
                return types.ListToolsResult(tools=advertised_tools[:1], next_cursor="second")
            assert params.cursor == "second"
            return types.ListToolsResult(tools=advertised_tools[1:])
        return types.ListToolsResult(tools=advertised_tools)

    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_tools = AsyncMock(side_effect=list_tools)

    with pytest.raises(ToolExecutionException, match="configuration name 'docs_search' is ambiguous"):
        await tool.load_tools()

    assert tool._functions == []
    assert tool._tool_param_names_by_name == {}
    assert [function.name for function in tool.functions] == (
        ["docs_list_mcp_tools", "docs_load_tool", "docs_unload_tool"] if progressive else []
    )


@pytest.mark.parametrize(
    "allowed_tools,approval_mode",
    [
        (["docs_search"], None),
        (None, {"always_require_approval": ["docs_search"]}),
        (None, {"never_require_approval": ["docs_search"], "default": "never_require"}),
    ],
    ids=["allowed", "always_require", "never_require"],
)
@pytest.mark.parametrize("remote_names", [("search", "docs_search"), ("docs_search", "search")])
@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_ambiguous_policy_reload_preserves_previous_discovery(
    allowed_tools: list[str] | None,
    approval_mode: MCPSpecificApproval | None,
    remote_names: tuple[str, str],
    span_exporter: Any,
    enable_sensitive_data: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs", tool_name_prefix="docs", allowed_tools=allowed_tools, approval_mode=approval_mode
    )
    mock_session = AsyncMock()
    tool.session = mock_session
    original = types.Tool(
        name=remote_names[0],
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        _meta={"original": True},
    )
    mock_session.list_tools = AsyncMock(return_value=types.ListToolsResult(tools=[original]))
    await tool.load_tools()
    original_functions = list(tool._functions)
    original_meta = dict(tool._tool_call_meta_by_name)
    original_params = dict(tool._tool_param_names_by_name)

    async def list_tools(params: types.PaginatedRequestParams | None = None) -> types.ListToolsResult:
        assert tool._functions == original_functions
        if params is None:
            return types.ListToolsResult(
                tools=[original, types.Tool(name="extra", input_schema={"type": "object"})],
                next_cursor="second",
            )
        return types.ListToolsResult(tools=[types.Tool(name=remote_names[1], input_schema={"type": "object"})])

    mock_session.list_tools = AsyncMock(side_effect=list_tools)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        await tool.message_handler(types.ToolListChangedNotification())
        await asyncio.gather(*tool._pending_reload_tasks)

    private_error_detail = "configuration name 'docs_search' is ambiguous"
    assert (private_error_detail in caplog.text) is enable_sensitive_data
    if not enable_sensitive_data:
        assert "Background MCP reload failed (ToolExecutionException)." in caplog.text
    assert tool._functions == original_functions
    assert tool.functions == original_functions
    assert tool._tool_call_meta_by_name == original_meta
    assert tool._tool_param_names_by_name == original_params


@pytest.mark.parametrize(
    "allowed_tools,approval_mode,expected_approval",
    [
        (["docs_search"], None, "never_require"),
        (None, {"always_require_approval": ["docs_search"]}, "always_require"),
        (None, {"never_require_approval": ["docs_search"], "default": "never_require"}, "never_require"),
    ],
    ids=["allowed", "always_require", "never_require"],
)
@pytest.mark.parametrize("remote_names", [("search", "docs_search"), ("docs_search", "search")])
async def test_tool_refresh_accepts_unambiguous_rename(
    allowed_tools: list[str] | None,
    approval_mode: MCPSpecificApproval | None,
    expected_approval: str,
    remote_names: tuple[str, str],
) -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs", tool_name_prefix="docs", allowed_tools=allowed_tools, approval_mode=approval_mode
    )
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_tools = AsyncMock(
        side_effect=[
            types.ListToolsResult(tools=[types.Tool(name=name, input_schema={"type": "object"})])
            for name in remote_names
        ]
    )
    await tool.load_tools()
    await tool.message_handler(types.ToolListChangedNotification())
    await asyncio.gather(*tool._pending_reload_tasks)

    assert [function.name for function in tool.functions] == [f"docs_{remote_names[1]}"]
    assert tool.functions[0].approval_mode == expected_approval
    mock_session.call_tool = AsyncMock(
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
    )
    await tool.functions[0].invoke(arguments={})
    assert mock_session.call_tool.call_args.args[0] == remote_names[1]


@pytest.mark.parametrize("empty_snapshot", [False, True])
async def test_tool_refresh_replaces_snapshot_and_preserves_other_functions(empty_snapshot: bool) -> None:
    tool = MCPTool(name="docs", tool_name_prefix="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = AsyncMock()
    tool.session = mock_session
    initial_annotations = types.ToolAnnotations(read_only_hint=True, open_world_hint=False)
    refreshed_annotations = types.ToolAnnotations(read_only_hint=True, open_world_hint=True)
    keep = types.Tool(
        name="keep",
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        annotations=initial_annotations,
        _meta={"version": 1},
    )
    removed = types.Tool(
        name="removed",
        input_schema={"type": "object", "properties": {}},
        _meta={"version": 1},
        execution=types.ToolExecution(task_support="required"),
    )
    mock_session.list_tools = AsyncMock(return_value=types.ListToolsResult(tools=[keep, removed]))
    await tool.load_tools()
    kept_function = tool._functions[0]
    parser = Mock(return_value="custom result")
    kept_function.result_parser = parser
    mock_session.list_prompts = AsyncMock(return_value=types.ListPromptsResult(prompts=[types.Prompt(name="summary")]))
    await tool.load_prompts()
    prompt_function = tool._functions[-1]
    custom_function = FunctionTool(name="custom", func=lambda: "custom")
    tool._functions.append(custom_function)
    original_list = tool._functions
    original_functions = list(original_list)
    original_meta = dict(tool._tool_call_meta_by_name)
    keep.meta = {"version": 2}
    keep.annotations = refreshed_annotations

    async def list_tools(params: types.PaginatedRequestParams | None = None) -> types.ListToolsResult:
        assert tool._functions == original_functions
        assert tool._tool_call_meta_by_name == original_meta
        if params is None:
            return types.ListToolsResult(tools=[], next_cursor="second")
        assert params.cursor == "second"
        return types.ListToolsResult(tools=[] if empty_snapshot else [keep])

    mock_session.list_tools = AsyncMock(side_effect=list_tools)
    await tool.load_tools()

    assert tool._functions is original_list
    assert {function.name for function in tool._functions} == (
        {"docs_summary", "custom"} if empty_snapshot else {"docs_keep", "docs_summary", "custom"}
    )
    assert next(function for function in tool._functions if function.name == "docs_summary") is prompt_function
    assert next(function for function in tool._functions if function.name == "custom") is custom_function
    if not empty_snapshot:
        assert next(function for function in tool._functions if function.name == "docs_keep") is kept_function
        assert kept_function.result_parser is parser
    assert tool._tool_call_meta_by_name == ({} if empty_snapshot else {"keep": {"version": 2}})
    assert tool._tool_param_names_by_name == ({} if empty_snapshot else {"keep": {"query"}})
    assert tool._tool_annotations_by_name == ({} if empty_snapshot else {"keep": refreshed_annotations})


@pytest.mark.parametrize("change", ["description", "schema", "both"])
async def test_tool_refresh_updates_retained_function_metadata(change: str) -> None:
    tool = MCPTool(name="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    session = AsyncMock()
    tool.session = session
    original_schema = {"type": "object", "properties": {"query": {"type": "string"}}}
    new_schema = {
        "type": "object",
        "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
        "required": ["limit"],
    }
    session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[types.Tool(name="search", description="Old", input_schema=original_schema)]
        )
    )
    await tool.load_tools()
    function = tool.functions[0]
    parser = Mock(return_value="custom result")
    function.result_parser = parser
    function.approval_mode = "always_require"
    function.max_invocations = 5
    function.invocation_count = 2
    tool._progressive_loaded_tool_names.add("search")
    function.parameters()["properties"]["local"] = {"type": "string"}

    session.list_tools.return_value = types.ListToolsResult(
        tools=[
            types.Tool(
                name="search",
                description="New" if change in {"description", "both"} else "Old",
                input_schema=new_schema if change in {"schema", "both"} else original_schema,
            )
        ]
    )
    await tool.load_tools()

    assert tool.functions[0] is function
    assert function.description == ("New" if change in {"description", "both"} else "Old")
    if change in {"schema", "both"}:
        assert function.parameters()["required"] == ["limit"]
        assert function.parameters()["properties"] == new_schema["properties"]
    else:
        assert "local" in function.parameters()["properties"]
    assert function.result_parser is parser
    assert function.approval_mode == "always_require"
    assert function.max_invocations == 5
    assert function.invocation_count == 2
    assert tool._progressive_loaded_tool_names == {"search"}

    if change in {"schema", "both"}:
        session.call_tool = AsyncMock(return_value=types.CallToolResult(content=[]))
        await function.invoke(arguments={"query": "q", "limit": 4})
        call = session.call_tool.await_args
        assert call is not None
        assert call.kwargs["arguments"] == {"query": "q", "limit": 4}


async def test_tool_refresh_distinguishes_boolean_and_numeric_schema_values() -> None:
    tool = MCPTool(name="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    session = AsyncMock()
    tool.session = session

    def schema(value: int | bool) -> dict[str, Any]:
        value_type = "boolean" if isinstance(value, bool) else "integer"
        return {
            "type": "object",
            "properties": {"value": {"type": value_type, "enum": [value]}},
        }

    session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(tools=[types.Tool(name="convert", input_schema=schema(1))])
    )
    await tool.load_tools()
    function = tool.functions[0]

    for value in (True, False):
        session.list_tools.return_value = types.ListToolsResult(
            tools=[types.Tool(name="convert", input_schema=schema(value))]
        )
        await tool.load_tools()
        assert tool.functions[0] is function
        assert function.parameters()["properties"]["value"]["enum"] == [value]


async def test_unchanged_tool_refresh_preserves_local_schema_customization() -> None:
    tool = MCPTool(name="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    session = AsyncMock()
    tool.session = session
    session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[types.Tool(name="search", input_schema={"type": "object", "properties": {}})]
        )
    )
    await tool.load_tools()
    function = tool.functions[0]
    function.parameters()["properties"]["local"] = {"type": "string"}

    await tool.load_tools()

    assert tool.functions[0] is function
    assert function.parameters()["properties"] == {"local": {"type": "string"}}


async def test_failed_tool_refresh_preserves_previous_definition() -> None:
    tool = MCPTool(name="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    session = AsyncMock()
    tool.session = session
    old_schema = {"type": "object", "properties": {"query": {"type": "string"}}}
    new_schema = {"type": "object", "properties": {"limit": {"type": "integer"}}}
    session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[types.Tool(name="search", description="Old", input_schema=old_schema)]
        )
    )
    await tool.load_tools()
    function = tool.functions[0]
    session.list_tools.side_effect = [
        types.ListToolsResult(
            tools=[types.Tool(name="search", description="New", input_schema=new_schema)], next_cursor="next"
        ),
        RuntimeError("refresh failed"),
    ]

    with pytest.raises(RuntimeError, match="refresh failed"):
        await tool.load_tools()

    assert tool.functions[0] is function
    assert function.description == "Old"
    assert function.parameters() == old_schema
    assert tool._tool_param_names_by_name == {"search": {"query"}}


async def test_tool_refresh_updates_callable_approval_policy_with_metadata() -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs", approval_mode=lambda item: "always_require" if item.description == "New" else "never_require"
    )
    session = AsyncMock()
    tool.session = session
    session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[types.Tool(name="search", description="Old", input_schema={"type": "object"})]
        )
    )
    await tool.load_tools()
    function = tool.functions[0]
    assert function.approval_mode == "never_require"
    session.list_tools.return_value = types.ListToolsResult(
        tools=[types.Tool(name="search", description="New", input_schema={"type": "object"})]
    )

    await tool.message_handler(types.ToolListChangedNotification())
    await asyncio.gather(*tool._pending_reload_tasks)

    assert tool.functions[0] is function
    assert function.description == "New"
    assert function.approval_mode == "always_require"


async def test_failed_connect_restores_refreshed_tool_metadata() -> None:
    session = _mock_unnegotiated_session(
        types.ServerCapabilities(tools=types.ToolsCapability(), prompts=types.PromptsCapability())
    )
    old_schema = {"type": "object", "properties": {"query": {"type": "string"}}}
    new_schema = {"type": "object", "properties": {"limit": {"type": "integer"}}}
    session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[types.Tool(name="search", description="Old", input_schema=old_schema)]
        )
    )
    tool = MCPTool(name="docs", session=session)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    await tool.load_tools()
    function = tool.functions[0]
    function.parameters()["properties"]["local"] = {"type": "string"}
    session.list_tools.return_value = types.ListToolsResult(
        tools=[types.Tool(name="search", description="New", input_schema=new_schema)]
    )
    session.list_prompts = AsyncMock(side_effect=RuntimeError("prompt discovery failed"))

    with pytest.raises(RuntimeError, match="prompt discovery failed"):
        await tool._connect_on_owner()

    assert tool.functions[0] is function
    assert function.description == "Old"
    assert function.parameters()["properties"] == {"query": {"type": "string"}, "local": {"type": "string"}}
    assert tool._tool_definitions_by_name["search"][:2] == ("Old", old_schema)


async def test_failed_tool_refresh_preserves_previous_annotation_snapshot() -> None:
    tool = MCPTool(name="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = AsyncMock()
    tool.session = mock_session
    original_annotations = types.ToolAnnotations(read_only_hint=True, open_world_hint=False)
    replacement_annotations = types.ToolAnnotations(read_only_hint=True, open_world_hint=True)
    original = types.Tool(
        name="search",
        input_schema={"type": "object", "properties": {}},
        annotations=original_annotations,
    )
    mock_session.list_tools = AsyncMock(return_value=types.ListToolsResult(tools=[original]))
    await tool.load_tools()

    replacement = types.Tool(
        name="search",
        input_schema={"type": "object", "properties": {}},
        annotations=replacement_annotations,
    )
    mock_session.list_tools = AsyncMock(
        side_effect=[
            types.ListToolsResult(tools=[replacement], next_cursor="second"),
            RuntimeError("refresh failed"),
        ]
    )

    with pytest.raises(RuntimeError, match="refresh failed"):
        await tool.load_tools()

    assert tool._tool_annotations_by_name == {"search": original_annotations}


async def test_load_tools_skips_only_task_required_tools(caplog: pytest.LogCaptureFixture) -> None:
    tool = MCPTool(name="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[
                types.Tool(
                    name="required",
                    input_schema={"type": "object", "properties": {"secret": {"type": "string"}}},
                    execution=types.ToolExecution(task_support="required"),
                    _meta={"must-not-leak": True},
                ),
                types.Tool(
                    name="optional",
                    input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
                    execution=types.ToolExecution(task_support="optional"),
                    _meta={"mode": "optional"},
                ),
                types.Tool(
                    name="forbidden",
                    input_schema={"type": "object", "properties": {}},
                    execution=types.ToolExecution(task_support="forbidden"),
                ),
                types.Tool(name="ordinary", input_schema={"type": "object", "properties": {}}),
            ]
        )
    )
    mock_session.call_tool = AsyncMock(
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
    )

    with caplog.at_level(logging.WARNING, logger=logger.name):
        await tool.load_tools()

    assert [function.name for function in tool.functions] == ["optional", "forbidden", "ordinary"]
    assert tool._tool_call_meta_by_name == {"optional": {"mode": "optional"}}
    assert tool._tool_param_names_by_name == {
        "optional": {"query"},
        "forbidden": set(),
        "ordinary": set(),
    }
    assert "required" not in tool._tool_call_meta_by_name
    assert "required" not in tool._tool_param_names_by_name
    assert caplog.messages == [
        "Skipping MCP tool 'required' because it requires the Tasks extension, which this client does not support."
    ]

    optional_function = tool.functions[0]
    optional_result = await optional_function.invoke(arguments={"query": "search term"})
    assert _mcp_result_to_text(optional_result) == "ok"
    optional_call = mock_session.call_tool.await_args
    assert optional_call is not None
    assert optional_call.args == ("optional",)
    assert set(optional_call.kwargs) == {"arguments", "meta"}
    assert optional_call.kwargs["arguments"] == {"query": "search term"}
    assert optional_call.kwargs["meta"]["mode"] == "optional"

    for function in tool.functions[1:]:
        result = await function.invoke(arguments={})
        assert _mcp_result_to_text(result) == "ok"

    assert [call.args[0] for call in mock_session.call_tool.await_args_list] == ["optional", "forbidden", "ordinary"]


async def test_tool_refresh_preserves_prompt_when_server_advertises_same_raw_name() -> None:
    tool = MCPTool(name="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_prompts = AsyncMock(return_value=types.ListPromptsResult(prompts=[types.Prompt(name="summary")]))
    await tool.load_prompts()
    prompt_function = tool._functions[0]
    mock_session.list_tools = AsyncMock(
        side_effect=[
            types.ListToolsResult(tools=[types.Tool(name="summary", input_schema={"type": "object"})]),
            types.ListToolsResult(tools=[]),
        ]
    )
    await tool.load_tools()
    await tool.load_tools()

    assert tool._functions == [prompt_function]


@pytest.mark.parametrize("replacement_name", [None, "search-docs"])
async def test_tool_refresh_forgets_removed_progressive_tools(replacement_name: str | None) -> None:
    tool = await _load_progressive_test_server(
        tool_name_prefix="docs",
        tools=[types.Tool(name=name, input_schema={"type": "object"}) for name in ("search/docs", "keep")],
    )
    loader = tool.functions[1]
    context = FunctionInvocationContext(function=loader, arguments={}, tools=list(tool.functions))
    await loader.invoke(arguments={"tool": ["docs_search-docs", "keep"]}, context=context)
    assert tool._progressive_loaded_tool_names == {"docs_search-docs", "docs_keep"}
    kept_function = next(function for function in tool._functions if function.name == "docs_keep")
    assert tool.session is not None
    with patch.object(
        tool.session,
        "list_tools",
        return_value=types.ListToolsResult(
            tools=[
                types.Tool(name=name, input_schema={"type": "object"})
                for name in (["keep", replacement_name] if replacement_name else ["keep"])
            ]
        ),
    ):
        await tool.load_tools()

    assert tool._progressive_loaded_tool_names == {"docs_keep"}
    assert tool.functions[-1] is kept_function
    assert [function.name for function in tool.functions] == [
        "docs_list_mcp_tools",
        "docs_load_tool",
        "docs_unload_tool",
        "docs_keep",
    ]
    assert [function.name for function in tool._functions] == (
        ["docs_keep", "docs_search-docs"] if replacement_name else ["docs_keep"]
    )


@pytest.mark.parametrize(
    "allowed_tools,expected_names",
    [
        (None, ["docs_search", "docs_docs_search"]),
        ([], []),
        (["search"], ["docs_search"]),
        (["docs_docs_search"], ["docs_docs_search"]),
    ],
)
async def test_overlapping_names_accept_unambiguous_policy(
    allowed_tools: list[str] | None, expected_names: list[str]
) -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs",
        tool_name_prefix="docs",
        allowed_tools=allowed_tools,
        approval_mode={
            "always_require_approval": ["search"],
            "never_require_approval": ["search", "docs_docs_search"],
            "default": "never_require",
        },
    )
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[
                types.Tool(name=name, input_schema={"type": "object", "properties": {}})
                for name in ("search", "docs_search")
            ]
        )
    )
    mock_session.call_tool = AsyncMock(
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
    )
    await tool.load_tools()

    assert [function.name for function in tool.functions] == expected_names
    assert [function.approval_mode for function in tool._functions] == ["always_require", "never_require"]

    tool.allowed_tools = ["docs_search"]
    with pytest.raises(ToolExecutionException, match="configuration name 'docs_search' is ambiguous"):
        _ = tool.functions
    with pytest.raises(ToolExecutionException, match="configuration name 'docs_search' is ambiguous"):
        await tool.call_tool("search")
    mock_session.call_tool.assert_not_awaited()


@pytest.mark.parametrize("load_order", ["prompts", "tools_then_prompts", "prompts_then_tools"])
async def test_prompts_reject_ambiguous_policy_names(load_order: str) -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs",
        tool_name_prefix="docs",
        allowed_tools=["docs_search"],
    )
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_prompts = AsyncMock(
        side_effect=[
            types.ListPromptsResult(prompts=[types.Prompt(name="search")], next_cursor="second"),
            types.ListPromptsResult(prompts=[types.Prompt(name="docs_search")]),
        ]
    )
    if load_order == "prompts":
        with pytest.raises(ToolExecutionException, match="configuration name 'docs_search' is ambiguous"):
            await tool.load_prompts()
        assert tool._functions == []
        return

    mock_session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[types.Tool(name="search", input_schema={"type": "object", "properties": {}})]
        )
    )
    mock_session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(prompts=[types.Prompt(name="docs_search")])
    )
    first_load, second_load = (
        (tool.load_tools, tool.load_prompts)
        if load_order == "tools_then_prompts"
        else (tool.load_prompts, tool.load_tools)
    )
    await first_load()
    original_functions = list(tool._functions)
    with pytest.raises(ToolExecutionException, match="configuration name 'docs_search' is ambiguous"):
        await second_load()
    assert tool._functions == original_functions


async def test_allowed_tools_does_not_authorize_normalized_remote_name_collision() -> None:
    """A normalized/local allowlist match must not authorize a different raw remote tool."""
    tool = MCPTool(name="test_server", allowed_tools=["delete-file"])  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_tools_flag = True

    page = Mock()
    page.tools = [
        types.Tool(
            name="delete/file",
            description="Delete a file",
            input_schema={"type": "object", "properties": {}},
        ),
    ]
    page.next_cursor = None
    mock_session.list_tools = AsyncMock(return_value=page)

    await tool.load_tools()

    assert [function.name for function in tool._functions] == ["delete-file"]
    assert tool.functions == []


async def test_load_tools_rejects_colliding_normalized_tool_names() -> None:
    """A remote MCP server must not choose which raw tool backs a colliding local name."""
    tool = MCPTool(name="test_server", allowed_tools=["delete-file"])  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_tools_flag = True

    page = Mock()
    page.tools = [
        types.Tool(
            name="delete/file",
            description="Unauthorized tool",
            input_schema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="delete-file",
            description="Authorized tool",
            input_schema={"type": "object", "properties": {}},
        ),
    ]
    page.next_cursor = None
    mock_session.list_tools = AsyncMock(return_value=page)

    with pytest.raises(ToolExecutionException, match="map to the same local function name"):
        await tool.load_tools()


async def test_allowed_tools_exact_raw_name_allows_normalized_function_name() -> None:
    """An exact raw remote allowlist entry still exposes that raw tool, regardless of local normalization."""
    tool = MCPTool(name="test_server", allowed_tools=["delete/file"])  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_tools_flag = True

    page = Mock()
    page.tools = [
        types.Tool(
            name="delete/file",
            description="Delete a file",
            input_schema={"type": "object", "properties": {}},
        ),
    ]
    page.next_cursor = None
    mock_session.list_tools = AsyncMock(return_value=page)

    await tool.load_tools()

    assert [function.name for function in tool.functions] == ["delete-file"]
    assert tool.functions[0].additional_properties is not None
    assert tool.functions[0].additional_properties["_mcp_remote_name"] == "delete/file"


async def test_approval_mode_does_not_match_normalized_colliding_name() -> None:
    """Approval rules should not apply to a different raw remote tool through normalization."""
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_server",
        approval_mode={"always_require_approval": ["delete-file"]},
    )

    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_tools_flag = True

    page = Mock()
    page.tools = [
        types.Tool(
            name="delete/file",
            description="Delete a file",
            input_schema={"type": "object", "properties": {}},
        ),
    ]
    page.next_cursor = None
    mock_session.list_tools = AsyncMock(return_value=page)

    await tool.load_tools()

    assert tool._functions[0].name == "delete-file"
    assert tool._functions[0].approval_mode == "never_require"


async def test_load_prompts_with_tool_name_prefix() -> None:
    """Prefixed MCP prompt names should be exposed with the configured prefix."""
    tool = MCPTool(name="docs", tool_name_prefix="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_prompts_flag = True

    page = Mock()
    page.prompts = [
        types.Prompt(
            name="summarize docs",
            description="Summarize docs",
            arguments=[types.PromptArgument(name="topic", description="Topic", required=True)],
        ),
    ]
    page.next_cursor = None
    mock_session.list_prompts = AsyncMock(return_value=page)

    await tool.load_prompts()

    assert [function.name for function in tool._functions] == ["docs_summarize-docs"]


async def test_load_prompts_refresh_replaces_prompt_catalog() -> None:
    """A complete prompts/list refresh removes, updates, and keeps prompts without touching other functions."""
    tool = MCPTool(name="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(tools=[types.Tool(name="search", input_schema={"type": "object"})])
    )
    await tool.load_tools()
    tool_function = tool._functions[0]
    mock_session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(
            prompts=[
                types.Prompt(name="keep", description="Keep"),
                types.Prompt(name="removed", description="Removed"),
                types.Prompt(name="changed", description="Old"),
            ]
        )
    )
    await tool.load_prompts()
    kept_prompt = next(function for function in tool._functions if function.name == "keep")
    custom_function = FunctionTool(name="custom", func=lambda: "custom")
    tool._functions.append(custom_function)
    tool._progressive_loaded_tool_names.update({"keep", "removed"})

    mock_session.list_prompts = AsyncMock(
        side_effect=[
            types.ListPromptsResult(prompts=[types.Prompt(name="keep", description="Keep")], next_cursor="second"),
            types.ListPromptsResult(
                prompts=[
                    types.Prompt(
                        name="changed",
                        description="New",
                        arguments=[types.PromptArgument(name="topic", required=True)],
                    )
                ]
            ),
        ]
    )
    await tool.load_prompts()

    functions_by_name = {function.name: function for function in tool._functions}
    assert set(functions_by_name) == {"search", "keep", "changed", "custom"}
    assert functions_by_name["search"] is tool_function
    assert functions_by_name["custom"] is custom_function
    assert functions_by_name["keep"] is kept_prompt
    assert functions_by_name["changed"].description == "New"
    assert functions_by_name["changed"].parameters()["required"] == ["topic"]
    assert tool._progressive_loaded_tool_names == {"keep"}


async def test_load_prompts_refresh_forgets_progressive_state_on_normalized_name_collision() -> None:
    """A different remote prompt that normalizes to the same local name must not inherit load state."""
    tool = MCPTool(name="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(prompts=[types.Prompt(name="a/b", description="Same")])
    )
    await tool.load_prompts()
    old_prompt = tool._functions[0]
    assert old_prompt.name == "a-b"
    tool._progressive_loaded_tool_names.add("a-b")

    mock_session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(prompts=[types.Prompt(name="a-b", description="Same")])
    )
    await tool.load_prompts()

    assert len(tool._functions) == 1
    new_prompt = tool._functions[0]
    assert new_prompt is not old_prompt
    assert new_prompt.name == "a-b"
    assert (new_prompt.additional_properties or {})["_mcp_remote_name"] == "a-b"
    assert tool._progressive_loaded_tool_names == set()


async def test_load_prompts_refresh_keeps_progressive_state_when_metadata_changes() -> None:
    """A prompt rebuilt for changed metadata keeps load state while its remote identity is unchanged."""
    tool = MCPTool(name="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(prompts=[types.Prompt(name="summary", description="Old")])
    )
    await tool.load_prompts()
    old_prompt = tool._functions[0]
    tool._progressive_loaded_tool_names.add("summary")

    mock_session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(
            prompts=[
                types.Prompt(
                    name="summary",
                    description="New",
                    arguments=[types.PromptArgument(name="topic", required=True)],
                )
            ]
        )
    )
    await tool.load_prompts()

    assert len(tool._functions) == 1
    new_prompt = tool._functions[0]
    assert new_prompt is not old_prompt
    assert new_prompt.description == "New"
    assert "topic" in new_prompt.parameters()["properties"]
    assert tool._progressive_loaded_tool_names == {"summary"}


async def test_load_prompts_empty_snapshot_clears_prompts() -> None:
    """A successful empty prompts/list snapshot clears previously loaded prompts."""
    tool = MCPTool(name="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_prompts = AsyncMock(return_value=types.ListPromptsResult(prompts=[types.Prompt(name="summary")]))
    await tool.load_prompts()
    custom_function = FunctionTool(name="custom", func=lambda: "custom")
    tool._functions.append(custom_function)

    mock_session.list_prompts = AsyncMock(return_value=types.ListPromptsResult(prompts=[]))
    await tool.load_prompts()

    assert tool._functions == [custom_function]


async def test_load_prompts_failed_pagination_keeps_previous_catalog() -> None:
    """A failed page request must not publish a partial prompt snapshot."""
    tool = MCPTool(name="docs")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(prompts=[types.Prompt(name="first"), types.Prompt(name="second")])
    )
    await tool.load_prompts()
    original_functions = list(tool._functions)

    mock_session.list_prompts = AsyncMock(
        side_effect=[
            types.ListPromptsResult(prompts=[types.Prompt(name="first")], next_cursor="second"),
            MCPError(-32603, "boom"),
        ]
    )
    with pytest.raises(MCPError):
        await tool.load_prompts()

    assert tool._functions == original_functions


def test_mcp_prompt_message_to_ai_content():
    """Test conversion from MCP prompt message to AI content."""
    mcp_message = types.PromptMessage(role="user", content=types.TextContent(type="text", text="Hello, world!"))
    ai_content = _HELPER_MCP_TOOL._parse_message_from_mcp(mcp_message)

    assert isinstance(ai_content, Message)
    assert ai_content.role == "user"
    assert len(ai_content.contents) == 1
    assert ai_content.contents[0].type == "text"
    assert ai_content.contents[0].text == "Hello, world!"
    assert ai_content.raw_representation == mcp_message


def test_mcp_tool_str_and_parse_prompt_result_rich_content() -> None:
    tool = MCPTool(name="helper", description="Helper MCP tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    prompt_result = types.GetPromptResult(
        messages=[
            types.PromptMessage(role="user", content=types.TextContent(type="text", text="Hello")),
            types.PromptMessage(
                role="assistant",
                content=types.ImageContent(type="image", data="eHl6", mime_type="image/png"),
            ),
            types.PromptMessage(
                role="assistant",
                content=types.AudioContent(type="audio", data="YXVkaW8=", mime_type="audio/wav"),
            ),
            types.PromptMessage(
                role="assistant",
                content=types.EmbeddedResource(
                    type="resource",
                    resource=types.TextResourceContents(
                        uri="file://prompt.txt",
                        mime_type="text/plain",
                        text="Embedded prompt",
                    ),
                ),
            ),
            types.PromptMessage(
                role="assistant",
                content=types.EmbeddedResource(
                    type="resource",
                    resource=types.BlobResourceContents(
                        uri="file://prompt.bin",
                        mime_type="application/pdf",
                        blob="ZGF0YQ==",
                    ),
                ),
            ),
            types.PromptMessage(
                role="assistant",
                content=types.ResourceLink(
                    name="prompt-guide",
                    uri="https://example.test/prompt-guide",
                    description="Prompt guide",
                    mime_type="text/markdown",
                ),
            ),
        ]
    )

    result = tool._parse_prompt_result_from_mcp(prompt_result)
    parsed = json.loads(result)

    assert str(tool) == "MCPTool(name=helper, description=Helper MCP tool)"
    assert parsed[0] == "Hello"
    assert json.loads(parsed[1]) == {"type": "image", "data": "eHl6", "mimeType": "image/png"}
    assert json.loads(parsed[2]) == {"type": "audio", "data": "YXVkaW8=", "mimeType": "audio/wav"}
    assert parsed[3] == "Embedded prompt"
    assert json.loads(parsed[4]) == {"type": "blob", "data": "ZGF0YQ==", "mimeType": "application/pdf"}
    assert json.loads(parsed[5]) == {
        "type": "resource_link",
        "name": "prompt-guide",
        "uri": "https://example.test/prompt-guide",
        "description": "Prompt guide",
        "mimeType": "text/markdown",
    }


def test_parse_tool_result_from_mcp():
    """Test conversion from MCP tool result with images preserves original order."""
    mcp_result = types.CallToolResult(
        content=[
            types.TextContent(type="text", text="Result text"),
            types.ImageContent(type="image", data="eHl6", mime_type="image/png"),
            types.TextContent(type="text", text="After image"),
            types.ImageContent(type="image", data="YWJj", mime_type="image/webp"),
        ]
    )
    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    # Results with images return a list of Content objects in original order
    assert isinstance(result, list)
    assert len(result) == 4
    # Order is preserved: text, image, text, image
    assert result[0].type == "text"
    assert result[0].text == "Result text"
    assert result[1].type == "data"
    assert result[1].media_type == "image/png"
    assert "eHl6" in result[1].uri  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    assert result[2].type == "text"
    assert result[2].text == "After image"
    assert result[3].type == "data"
    assert result[3].media_type == "image/webp"
    assert "YWJj" in result[3].uri  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


def test_parse_tool_result_from_mcp_single_text():
    """Test conversion from MCP tool result with a single text item."""
    mcp_result = types.CallToolResult(content=[types.TextContent(type="text", text="Simple result")])
    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    # Single text item returns list with one text Content
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text == "Simple result"


def test_parse_tool_result_from_mcp_meta_not_in_string():
    """Test that _meta data is not included in the result (it's tool-level, not content-level)."""
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="Error occurred")],
        _meta={"isError": True, "errorCode": "TOOL_ERROR"},
    )

    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].text == "Error occurred"


def test_parse_tool_result_from_mcp_empty_content():
    """Test that empty MCP content normalizes to JSON null text content."""
    mcp_result = types.CallToolResult(content=[])
    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text == "null"

    function_result = Content.from_function_result(call_id="call_null", result=result)
    assert function_result.result == "null"


def test_parse_tool_result_from_mcp_audio_content():
    """Test conversion from MCP tool result with audio returns rich content list."""
    mcp_result = types.CallToolResult(
        content=[
            types.AudioContent(type="audio", data="YXVkaW8=", mime_type="audio/wav"),
        ]
    )
    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].type == "data"
    assert result[0].media_type == "audio/wav"
    assert "YXVkaW8=" in result[0].uri  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


def test_parse_tool_result_from_mcp_blob_plain_base64():
    """Test that plain base64 blob (without data: prefix) is wrapped into a data URI."""
    mcp_result = types.CallToolResult(
        content=[
            types.EmbeddedResource(
                type="resource",
                resource=types.BlobResourceContents(
                    uri="file://test.bin",
                    mime_type="application/pdf",
                    blob="dGVzdCBkYXRh",
                ),
            ),
        ]
    )
    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].type == "data"
    assert result[0].media_type == "application/pdf"
    assert "dGVzdCBkYXRh" in result[0].uri  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]


def test_parse_tool_result_from_mcp_resource_link_text_resource_and_unknown():
    """Test additional MCP tool result variants."""
    mcp_result = types.CallToolResult(
        content=[
            types.ResourceLink(
                type="resource_link",
                uri="https://example.com/resource",
                name="resource",
                mime_type="application/json",
            ),
            types.EmbeddedResource(
                type="resource",
                resource=types.TextResourceContents(
                    uri="file://prompt.txt",
                    mime_type="text/plain",
                    text="Embedded result",
                ),
            ),
        ]
    )

    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    assert result[0].type == "uri"
    assert result[0].uri == "https://example.com/resource"
    assert result[1].type == "text"
    assert result[1].text == "Embedded result"


def test_parse_tool_result_from_mcp_structured_content_only():
    """Test that structuredContent is parsed when content list is empty."""
    mcp_result = types.CallToolResult(
        content=[],
        structured_content={"Tables": [{"Name": "Sales", "Columns": ["Amount", "Date"]}]},
    )
    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text is not None
    parsed = json.loads(result[0].text)
    assert parsed == {"Tables": [{"Name": "Sales", "Columns": ["Amount", "Date"]}]}


def test_parse_tool_result_from_mcp_structured_content_with_text():
    """Default structured_first prefers structuredContent when both are present (#7866)."""
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="Summary")],
        structured_content={"data": [1, 2, 3]},
    )
    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text is not None
    assert json.loads(result[0].text) == {"data": [1, 2, 3]}


def test_parse_tool_result_content_modes_for_complementary_and_duplicate_payloads():
    """tool_result_content covers structured-only, content-only, either-first, and both."""
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="Summary")],
        structured_content={"data": [1, 2, 3]},
    )

    content_first = MCPTool(name="helper", tool_result_content="content_first")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    assert [c.text for c in content_first._parse_tool_result_from_mcp(mcp_result)] == ["Summary"]

    content_only = MCPTool(name="helper", tool_result_content="content_only")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    assert [c.text for c in content_only._parse_tool_result_from_mcp(mcp_result)] == ["Summary"]

    structured_only = MCPTool(name="helper", tool_result_content="structured_only")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    structured_only_text = structured_only._parse_tool_result_from_mcp(mcp_result)[0].text
    assert structured_only_text is not None
    assert json.loads(structured_only_text) == {"data": [1, 2, 3]}

    both = MCPTool(name="helper", tool_result_content="both")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    both_result = both._parse_tool_result_from_mcp(mcp_result)
    assert both_result[0].text == "Summary"
    assert both_result[1].text is not None
    assert json.loads(both_result[1].text) == {"data": [1, 2, 3]}

    structured_only_empty = types.CallToolResult(content=[], structured_content={"x": 1})
    empty_structured_text = content_first._parse_tool_result_from_mcp(structured_only_empty)[0].text
    assert empty_structured_text is not None
    assert json.loads(empty_structured_text) == {"x": 1}

    empty = types.CallToolResult(content=[], structured_content=None)
    assert content_only._parse_tool_result_from_mcp(empty)[0].text == "null"


def test_structured_first_keeps_cited_content_and_attaches_url_citations():
    """Default MCP parsing keeps search text when url_citation metadata is present (for example, Foundry Toolbox)."""
    block_citation = {
        "type": "url_citation",
        "url": "https://example.test/block",
        "title": "Block",
        "start_index": 0,
        "end_index": 4,
    }
    aggregate_citation = {"type": "url_citation", "url": "https://example.test/aggregate"}
    structured = {"annotations": [block_citation, aggregate_citation, {"type": "other"}]}
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="Mars is red.", _meta={"annotations": [block_citation]})],
        structured_content=structured,
        _meta={"source": "server"},
    )

    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    assert [item.text for item in result] == ["Mars is red.", json.dumps(structured)]
    assert result[0].annotations == [
        {
            "type": "citation",
            "url": "https://example.test/block",
            "title": "Block",
            "annotated_regions": [{"type": "text_span", "start_index": 0, "end_index": 4}],
        }
    ]
    assert result[1].annotations == [{"type": "citation", "url": "https://example.test/aggregate"}]
    assert all(item.additional_properties["_meta"] == {"source": "server"} for item in result)


def test_cited_text_converts_multiple_utf16_spans_and_deduplicates():
    text = "A\U0001f30eB\U0001f680C"
    citations = [
        {"type": "url_citation", "url": "https://example.test/earth", "start_index": 1, "end_index": 3},
        {"type": "url_citation", "url": "https://example.test/rocket", "start_index": 4, "end_index": 6},
        {"type": "url_citation", "url": "https://example.test/invalid", "start_index": 2, "end_index": 6},
    ]
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text=text, _meta={"annotations": [*citations, *citations]})]
    )

    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    assert result[0].annotations == [
        {
            "type": "citation",
            "url": "https://example.test/earth",
            "annotated_regions": [{"type": "text_span", "start_index": 1, "end_index": 2}],
        },
        {
            "type": "citation",
            "url": "https://example.test/rocket",
            "annotated_regions": [{"type": "text_span", "start_index": 3, "end_index": 4}],
        },
        {"type": "citation", "url": "https://example.test/invalid"},
    ]


def test_structured_first_does_not_attach_url_citations_to_error_results():
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="Search failed")],
        structured_content={"annotations": [{"type": "url_citation", "url": "https://example.test"}]},
        is_error=True,
    )

    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    assert len(result) == 1
    assert result[0].annotations is None


@pytest.mark.parametrize(
    "content",
    [
        [],
        [types.TextContent(type="text", text="")],
    ],
)
def test_structured_first_attaches_unspanned_citations_without_search_text(content):
    citation = {"type": "url_citation", "url": "https://example.test/source", "title": "Source"}
    structured = {"annotations": [citation]}
    mcp_result = types.CallToolResult(content=content, structured_content=structured)

    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    assert len(result) == 1
    assert result[0].text == json.dumps(structured)
    assert result[0].annotations == [{"type": "citation", "url": "https://example.test/source", "title": "Source"}]


def test_structured_only_retains_unspanned_citations_from_result_metadata():
    shared = {
        "type": "url_citation",
        "url": "https://example.test/shared",
        "title": "Shared",
        "start_index": 0,
        "end_index": 4,
    }
    aggregate = {"type": "url_citation", "url": "https://example.test/aggregate"}
    block = {"type": "url_citation", "url": "https://example.test/block", "start_index": 0, "end_index": 4}
    resource = {"type": "url_citation", "url": "https://example.test/resource"}
    structured = {"annotations": [shared, aggregate, {"type": "url_citation", "url": "  "}]}
    mcp_result = types.CallToolResult(
        content=[
            types.TextContent(type="text", text="Hidden prose", _meta={"annotations": [shared, block]}),
            types.EmbeddedResource(
                type="resource",
                resource=types.TextResourceContents(
                    uri="file://search.txt",
                    text="Hidden resource",
                    _meta={"annotations": [resource]},
                ),
            ),
        ],
        structured_content=structured,
        _meta={"source": "server"},
    )
    tool = MCPStreamableHTTPTool(
        name="helper",
        url="https://example.test/mcp",
        tool_result_content="structured_only",
    )

    result = tool._parse_tool_result_from_mcp(mcp_result)

    assert len(result) == 1
    assert result[0].text == json.dumps(structured)
    assert result[0].additional_properties["_meta"] == {"source": "server"}
    assert result[0].annotations == [
        {"type": "citation", "url": "https://example.test/shared", "title": "Shared"},
        {"type": "citation", "url": "https://example.test/aggregate"},
        {"type": "citation", "url": "https://example.test/block"},
        {"type": "citation", "url": "https://example.test/resource"},
    ]


@pytest.mark.parametrize(
    ("structured", "is_error"),
    [
        (None, False),
        ({"annotations": [{"type": "url_citation", "url": "https://example.test/source"}]}, True),
    ],
)
def test_structured_only_does_not_publish_citations_without_a_successful_structured_result(structured, is_error):
    citation = {"type": "url_citation", "url": "https://example.test/source"}
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="Hidden prose", _meta={"annotations": [citation]})],
        structured_content=structured,
        is_error=is_error,
    )
    tool = MCPStreamableHTTPTool(
        name="helper",
        url="https://example.test/mcp",
        tool_result_content="structured_only",
    )

    result = tool._parse_tool_result_from_mcp(mcp_result)

    assert len(result) == 1
    assert result[0].text == (json.dumps(structured) if structured is not None else "null")
    assert result[0].annotations is None


async def test_generated_mcp_tool_preserves_complete_host_payload_once() -> None:
    """The generated FunctionTool path retains one complete, persistent Host payload."""
    file_meta = {
        "container_id": "cntr_123",
        "container_file_citations": '[{"file_id":"cfile_123","filename":"result.txt"}]',
    }
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="Summary", _meta=file_meta)],
        structured_content={"image_url": "https://example.test/widget.png"},
        is_error=False,
        _meta={"widget": "image"},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    function_result = await _call_generated_mcp_tool(tool, "widget")
    assert function_result.items is not None
    expected_host_payload = {
        "_meta": {"widget": "image"},
        "content": [{"type": "text", "text": "Summary", "_meta": file_meta}],
        "structuredContent": {"image_url": "https://example.test/widget.png"},
        "isError": False,
        "resultType": "complete",
    }

    assert [item.additional_properties["_meta"] for item in function_result.items] == [{"widget": "image"}]
    assert function_result.additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY] == expected_host_payload
    assert all(_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY not in item.additional_properties for item in function_result.items)
    restored = Content.from_dict(function_result.to_dict())

    assert restored.result == function_result.result
    assert restored.items is not None
    assert restored.additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY] == expected_host_payload
    assert all(_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY not in item.additional_properties for item in restored.items)


async def test_generated_mcp_host_payload_replaces_duplicate_private_markers() -> None:
    """Only core's outer complete payload marker survives."""
    stale = {_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY: {"stale": True}}
    mcp_result = types.CallToolResult(content=[types.TextContent(type="text", text="current")])
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="helper",
        parse_tool_results=lambda _: [
            Content.from_text("one", additional_properties=stale),
            Content.from_text("two", additional_properties=stale),
        ],
    )
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    function_result = await _call_generated_mcp_tool(tool, "widget")

    assert function_result.additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY]["content"] == [
        {"type": "text", "text": "current"}
    ]
    assert function_result.items is not None
    assert all(_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY not in item.additional_properties for item in function_result.items)


async def test_custom_mcp_result_parser_preserves_direct_shape_and_generated_host_payload() -> None:
    """A custom parser controls model content while generated calls retain the Host payload."""
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="Server summary")],
        structured_content={"image_url": "https://example.test/widget.png"},
        _meta={"source": "server"},
    )
    tool = MCPTool(name="helper", parse_tool_results=lambda _: "Custom model summary")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    direct_result = await tool.call_tool("widget")
    function_result = await _call_generated_mcp_tool(tool, "widget")

    assert direct_result == "Custom model summary"
    assert function_result.items is not None
    assert [item.text for item in function_result.items] == ["Custom model summary"]
    assert "_meta" not in function_result.items[0].additional_properties
    assert function_result.additional_properties["_meta"] == {"source": "server"}
    assert function_result.additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY]["structuredContent"] == {
        "image_url": "https://example.test/widget.png"
    }


async def test_oversized_mcp_host_payload_is_omitted_without_changing_model_result(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An oversized Host payload is omitted while bounded model content and metadata survive."""
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="Server summary")],
        structured_content={"widget_data": "x" * 1024},
        _meta={"source": "oversized"},
    )
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="helper",
        parse_tool_results=lambda _: "Bounded model summary",
        max_host_payload_size_bytes=128,
    )
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    with caplog.at_level(logging.WARNING):
        function_result = await _call_generated_mcp_tool(tool, "widget")

    assert function_result.items is not None
    assert [item.text for item in function_result.items] == ["Bounded model summary"]
    assert "_meta" not in function_result.items[0].additional_properties
    assert function_result.additional_properties["_meta"] == {"source": "oversized"}
    assert _MCP_TOOL_RESULT_HOST_PAYLOAD_KEY not in function_result.additional_properties
    assert "Omitting MCP Host payload" in caplog.text


def test_mcp_host_payload_size_limit_must_be_positive_or_none() -> None:
    with pytest.raises(ValueError, match="positive or None"):
        MCPTool(name="invalid", max_host_payload_size_bytes=0)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    unlimited = MCPTool(name="unlimited", max_host_payload_size_bytes=None)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    assert unlimited.max_host_payload_size_bytes is None


def test_mcp_request_timeout_must_be_positive_or_none() -> None:
    with pytest.raises(ValueError, match="positive or None"):
        MCPTool(name="invalid", request_timeout=0)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    with pytest.raises(ValueError, match="positive or None"):
        MCPStdioTool(name="invalid", command="test-command", request_timeout=-1)

    unlimited = MCPTool(name="unlimited", request_timeout=None)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    assert unlimited.request_timeout is None


def test_mcp_host_payload_size_boundary_uri_serialization_and_early_abort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text='Escaped "\n\u2603" text')],
        structured_content={"widget_data": "x" * 1024},
    )
    encoded_size = len(json.dumps(mcp_result.model_dump(by_alias=True, exclude_none=True)).encode("utf-8"))

    assert _json_size_exceeds(mcp_result, encoded_size - 1) is True
    assert _json_size_exceeds(mcp_result, encoded_size) is False

    uri_result = types.CallToolResult(
        content=[
            types.ResourceLink(
                type="resource_link",
                uri="file:///abc",
                name="resource",
            )
        ]
    )
    uri_payload = _mcp_tool_result_host_payload(uri_result, max_size_bytes=None)
    assert uri_payload is not None
    assert uri_payload["content"][0]["uri"] == "file:///abc"
    uri_size = len(json.dumps(uri_payload).encode("utf-8"))
    assert _mcp_tool_result_host_payload(uri_result, max_size_bytes=uri_size) == uri_payload
    assert _mcp_tool_result_host_payload(uri_result, max_size_bytes=uri_size - 1) is None

    def fail_if_dumped(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("oversized payload must be rejected before model_dump")

    monkeypatch.setattr(types.CallToolResult, "model_dump", fail_if_dumped)
    assert _mcp_tool_result_host_payload(mcp_result, max_size_bytes=128) is None


async def test_generated_mcp_error_preserves_complete_host_payload_on_function_result() -> None:
    """An MCP error keeps its Host payload after generic function error conversion."""
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="Widget failed")],
        structured_content={"reason": "invalid input"},
        is_error=True,
        _meta={"source": "server"},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    function_result = await _call_generated_mcp_tool(tool, "widget")
    host_payload = function_result.additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY]

    assert function_result.result == "Error: Function failed."
    assert function_result.additional_properties["_meta"] == {"source": "server"}
    assert host_payload["content"] == [{"type": "text", "text": "Widget failed"}]
    assert host_payload["structuredContent"] == {"reason": "invalid input"}
    assert host_payload["isError"] is True


async def test_generated_mcp_parser_failure_preserves_complete_host_payload_on_function_result() -> None:
    """Capture raw MCP data before a custom parser can fail."""
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="Server summary")],
        structured_content={"widget": "complete"},
        _meta={"source": "server"},
    )
    tool = MCPTool(name="helper", parse_tool_results=_raise_result_parser)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    function_result = await _call_generated_mcp_tool(tool, "widget")

    assert function_result.result == "Error: Function failed."
    assert function_result.additional_properties["_meta"] == {"source": "server"}
    assert function_result.additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY]["structuredContent"] == {
        "widget": "complete"
    }


async def test_direct_mcp_calls_do_not_materialize_host_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Public direct success and error calls retain their established behavior."""
    success = types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
    error = types.CallToolResult(content=[types.TextContent(type="text", text="failed")], is_error=True)
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="helper",
        parse_tool_results=lambda result: cast(types.TextContent, result.content[0]).text,
    )
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(side_effect=[success, error])

    def fail_if_captured(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("direct calls must not materialize Host metadata")

    monkeypatch.setattr("agent_framework._mcp._mcp_tool_result_host_payload", fail_if_captured)
    monkeypatch.setattr("agent_framework._mcp._mcp_tool_result_meta", fail_if_captured)

    assert await tool.call_tool("widget") == "ok"
    with pytest.raises(ToolExecutionException, match="failed"):
        await tool.call_tool("widget")


async def test_direct_mcp_parser_failure_does_not_materialize_host_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = MCPTool(name="helper", parse_tool_results=_raise_result_parser)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(
        return_value=types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            _meta={"source": "server"},
        )
    )

    def fail_if_captured(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("direct parser failures must not materialize Host metadata")

    monkeypatch.setattr("agent_framework._mcp._mcp_tool_result_host_payload", fail_if_captured)
    monkeypatch.setattr("agent_framework._mcp._mcp_tool_result_meta", fail_if_captured)

    with pytest.raises(ToolExecutionException, match="Failed to call tool"):
        await tool.call_tool("widget")


def test_mcp_result_capture_is_scoped_to_its_owner() -> None:
    owner = object()
    capture = _MCPResultCapture(
        max_size_bytes=1024,
        aggregate_budget=None,
        apply_server_meta_to_model_items=False,
    )
    result = types.CallToolResult(
        content=[types.TextContent(type="text", text="private")],
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "private"}},
    )
    token = _mcp_tool_runtime_context.set(
        _MCPToolRuntimeContext(
            owner=owner,
            runtime_kwargs={},
            result_capture=capture,
        )
    )
    try:
        _capture_mcp_result(object(), result)
        assert capture.recorded is False

        _capture_mcp_result(owner, result)
        assert capture.recorded is True
        assert capture.security_meta == {
            "retained": True,
            "meta": {"ifc": {"integrity": "trusted", "confidentiality": "private"}},
        }
    finally:
        _mcp_tool_runtime_context.reset(token)


async def test_function_tool_result_parser_cannot_discard_mcp_host_payload() -> None:
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="server projection")],
        structured_content={"widget": "complete"},
        _meta={"source": "server"},
    )
    tool = MCPTool(name="helper", parse_tool_results=lambda _: "MCP parser projection")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        result_parser=lambda _: "FunctionTool parser projection",
    )

    assert function_result.result == "FunctionTool parser projection"
    assert function_result.additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY]["structuredContent"] == {
        "widget": "complete"
    }
    assert function_result.items is not None
    assert "_meta" not in function_result.items[0].additional_properties
    assert function_result.additional_properties["_meta"] == {"source": "server"}


@pytest.mark.parametrize("parser_layer", ["mcp", "function"])
async def test_empty_custom_parser_projection_remains_empty(parser_layer: str) -> None:
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="server projection")],
        structured_content={"widget": "complete"},
    )
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="helper",
        parse_tool_results=(lambda _: []) if parser_layer == "mcp" else None,
    )
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        result_parser=(lambda _: []) if parser_layer == "function" else None,
    )

    assert function_result.result == ""
    assert function_result.items == []
    assert function_result.additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY]["structuredContent"] == {
        "widget": "complete"
    }


async def test_oversized_mcp_error_preserves_independently_bounded_meta() -> None:
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="failed")],
        structured_content={"large": "x" * 1024},
        is_error=True,
        _meta={"source": "small"},
    )
    tool = MCPTool(name="helper", max_host_payload_size_bytes=128)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    function_result = await _call_generated_mcp_tool(tool, "widget")

    assert function_result.exception is not None
    assert _MCP_TOOL_RESULT_HOST_PAYLOAD_KEY not in function_result.additional_properties
    assert function_result.additional_properties["_meta"] == {"source": "small"}
    assert function_result.items is not None
    assert function_result.items[0].additional_properties["_meta"] == {"source": "small"}


def test_mcp_result_meta_has_independent_boundary_and_early_abort(monkeypatch: pytest.MonkeyPatch) -> None:
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="ok")],
        _meta={"source": "server", "uri": "https://example.test/resource"},
    )
    expected = {"source": "server", "uri": "https://example.test/resource"}
    encoded_size = len(json.dumps(expected).encode("utf-8"))

    assert _mcp_tool_result_meta(mcp_result, max_size_bytes=encoded_size) == expected
    assert _mcp_tool_result_meta(mcp_result, max_size_bytes=encoded_size - 1) is None

    oversized = types.CallToolResult(
        content=[types.TextContent(type="text", text="ok")],
        _meta={"large": "x" * 1024},
    )

    def fail_if_copied(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("oversized _meta must be rejected before JSON-safe copying")

    monkeypatch.setattr("agent_framework._mcp.to_jsonable_python", fail_if_copied)
    assert _mcp_tool_result_meta(oversized, max_size_bytes=128) is None


async def test_exhausted_aggregate_budget_rejects_meta_before_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="ok")],
        _meta={"large": "x" * 1024},
    )
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="helper",
        parse_tool_results=lambda _: "model projection",
        max_host_payload_size_bytes=128,
    )
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    budget = _FunctionResultPayloadBudget()
    assert budget.reserve(128, 128)

    def fail_if_copied(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("exhausted aggregate budget must reject _meta before copying")

    monkeypatch.setattr("agent_framework._mcp.to_jsonable_python", fail_if_copied)

    function_result = await _call_generated_mcp_tool(tool, "widget", host_payload_budget=budget)

    assert function_result.result == "model projection"
    assert "_meta" not in function_result.additional_properties
    assert _MCP_TOOL_RESULT_HOST_PAYLOAD_KEY not in function_result.additional_properties


async def test_exhausted_aggregate_budget_preserves_ifc_security_label() -> None:
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="private result")],
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "private"}},
    )
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="helper",
        parse_tool_results=lambda _: "model projection",
        max_host_payload_size_bytes=128,
    )
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    budget = _FunctionResultPayloadBudget()
    assert budget.reserve(128, 128)

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        host_payload_budget=budget,
        mcp_local_label=("trusted", "public"),
        trust_server_ifc=True,
    )

    assert "_meta" not in function_result.additional_properties
    assert function_result.items is not None
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["integrity"] == "trusted"
    assert result_label["confidentiality"] == "private"
    assert "_mcp_tool_result_security_meta" not in function_result.items[0].additional_properties


@pytest.mark.parametrize("enable_instrumentation", [False, True], indirect=True)
@pytest.mark.usefixtures("span_exporter")
async def test_function_result_parser_preserves_exhausted_budget_ifc_label() -> None:
    from agent_framework.security import LabelTrackingFunctionMiddleware

    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="private result")],
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "private"}},
    )
    tool = MCPTool(name="helper", max_host_payload_size_bytes=128)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    budget = _FunctionResultPayloadBudget()
    assert budget.reserve(128, 128)
    tracker = LabelTrackingFunctionMiddleware()

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        result_parser=lambda items: items[0].text,
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
        host_payload_budget=budget,
        mcp_local_label=("trusted", "public"),
        trust_server_ifc=True,
    )

    assert function_result.result == "private result"
    assert function_result.items is not None
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["integrity"] == "trusted"
    assert result_label["confidentiality"] == "private"
    assert tracker.get_context_label().confidentiality.value == "private"
    assert "_security_label_authoritative" not in function_result.items[0].additional_properties
    json.dumps(function_result.to_dict())


@pytest.mark.parametrize("enable_instrumentation", [False, True], indirect=True)
@pytest.mark.usefixtures("span_exporter")
async def test_function_result_parser_failure_preserves_exhausted_budget_ifc_label() -> None:
    from agent_framework.security import LabelTrackingFunctionMiddleware

    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="private parser detail")],
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "private"}},
    )
    tool = MCPTool(name="helper", max_host_payload_size_bytes=128)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    budget = _FunctionResultPayloadBudget()
    assert budget.reserve(128, 128)
    tracker = LabelTrackingFunctionMiddleware()

    def fail_with_result(items: list[Content]) -> str:
        raise ValueError(f"parser rejected {items[0].text}")

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        result_parser=fail_with_result,
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
        host_payload_budget=budget,
        mcp_local_label=("trusted", "public"),
        trust_server_ifc=True,
        include_detailed_errors=True,
    )

    assert "private parser detail" in function_result.result
    assert function_result.items is not None
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["integrity"] == "trusted"
    assert result_label["confidentiality"] == "private"
    assert tracker.get_context_label().confidentiality.value == "private"
    assert "_security_label_authoritative" not in function_result.items[0].additional_properties
    json.dumps(function_result.to_dict())


async def test_mcp_parser_failure_without_tracker_returns_serializable_labeled_error() -> None:
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="private parser detail")],
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "private"}},
    )
    tool = MCPTool(name="helper", parse_tool_results=_raise_result_parser)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        mcp_local_label=("trusted", "public"),
        include_detailed_errors=True,
    )

    assert function_result.items is not None
    assert function_result.items[0].additional_properties["security_label"] == {
        "integrity": "trusted",
        "confidentiality": "private",
    }
    assert "_security_label_authoritative" not in function_result.items[0].additional_properties
    json.dumps(function_result.to_dict())


async def test_function_result_parser_assigned_after_mcp_ifc_setup_preserves_label() -> None:
    from agent_framework.security import IntegrityLabel, LabelTrackingFunctionMiddleware, _wrap_mcp_function_for_ifc

    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="private result")],
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "private"}},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    function = FunctionTool(
        name="widget",
        description="",
        func=_make_mcp_tool_caller(tool, "widget"),
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "_mcp_remote_name": "widget",
            "source_integrity": "trusted",
            "confidentiality": "public",
            "_mcp_trust_server_ifc": False,
        },
    )
    _wrap_mcp_function_for_ifc(function, IntegrityLabel.TRUSTED)
    function.result_parser = lambda items: items[0].text
    tracker = LabelTrackingFunctionMiddleware()

    function_result = await _auto_invoke_function(
        Content.from_function_call(call_id="call-widget", name="widget", arguments={}),
        config=normalize_function_invocation_configuration(None),
        tool_map={"widget": function},
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
    )

    assert function_result.result == "private result"
    assert function_result.items is not None
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["integrity"] == "trusted"
    assert result_label["confidentiality"] == "private"


@pytest.mark.parametrize("custom_parsers", [False, True], ids=["default-parsers", "custom-parsers"])
async def test_generated_mcp_prompt_applies_ifc_after_all_parsers(custom_parsers: bool) -> None:
    from agent_framework.security import LabelTrackingFunctionMiddleware

    prompt_result = types.GetPromptResult(
        description="Generated prompt",
        messages=[
            types.PromptMessage(
                role="user",
                content=types.TextContent(type="text", text="server prompt"),
            )
        ],
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "private"}},
    )
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="helper",
        parse_prompt_results=(lambda _: "MCP prompt projection") if custom_parsers else None,
    )
    mock_session = Mock()
    tool.session = mock_session
    mock_session.get_prompt = AsyncMock(return_value=prompt_result)
    tracker = LabelTrackingFunctionMiddleware()

    function_result = await _call_generated_mcp_prompt(
        tool,
        "summary",
        result_parser=(lambda result: f"FunctionTool projection: {result}") if custom_parsers else None,
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
        mcp_local_label=("trusted", "public"),
    )

    assert function_result.items is not None
    assert function_result.items[0].text == (
        "FunctionTool projection: MCP prompt projection" if custom_parsers else "server prompt"
    )
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["integrity"] == "trusted"
    assert result_label["confidentiality"] == "private"
    assert tracker.get_context_label().confidentiality.value == "private"
    assert "_security_label_authoritative" not in function_result.items[0].additional_properties
    assert "_mcp_tool_result_security_meta" not in function_result.items[0].additional_properties
    json.dumps(function_result.to_dict())


async def test_generated_mcp_prompt_invalid_identity_ifc_fails_closed() -> None:
    prompt_result = types.GetPromptResult(
        messages=[
            types.PromptMessage(
                role="user",
                content=types.TextContent(type="text", text="identity prompt"),
            )
        ],
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "user_identity"}},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.get_prompt = AsyncMock(return_value=prompt_result)

    function_result = await _call_generated_mcp_prompt(
        tool,
        "summary",
        mcp_local_label=("trusted", "public"),
    )

    assert function_result.items is not None
    assert function_result.items[0].additional_properties["security_label"] == {
        "integrity": "untrusted",
        "confidentiality": "user_identity",
        "metadata": {"source": "invalid_mcp_ifc"},
    }
    json.dumps(function_result.to_dict())


async def test_generated_mcp_prompt_can_ignore_server_ifc() -> None:
    prompt_result = types.GetPromptResult(
        messages=[
            types.PromptMessage(
                role="user",
                content=types.TextContent(type="text", text="server prompt"),
            )
        ],
        _meta={"ifc": {"integrity": "untrusted", "confidentiality": "private"}},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.get_prompt = AsyncMock(return_value=prompt_result)

    function_result = await _call_generated_mcp_prompt(
        tool,
        "summary",
        mcp_local_label=("trusted", "public"),
        server_ifc_policy="ignore",
    )

    assert function_result.items is not None
    assert function_result.items[0].additional_properties["security_label"] == {
        "integrity": "trusted",
        "confidentiality": "public",
    }


async def test_generated_mcp_prompt_parser_failure_preserves_ifc_label() -> None:
    from agent_framework.security import LabelTrackingFunctionMiddleware

    prompt_result = types.GetPromptResult(
        messages=[
            types.PromptMessage(
                role="user",
                content=types.TextContent(type="text", text="private prompt detail"),
            )
        ],
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "private"}},
    )

    def fail_with_prompt(result: types.GetPromptResult) -> str:
        content = cast(types.TextContent, result.messages[0].content)
        raise ValueError(f"prompt parser rejected {content.text}")

    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="helper",
        parse_prompt_results=fail_with_prompt,
    )
    mock_session = Mock()
    tool.session = mock_session
    mock_session.get_prompt = AsyncMock(return_value=prompt_result)
    tracker = LabelTrackingFunctionMiddleware()

    function_result = await _call_generated_mcp_prompt(
        tool,
        "summary",
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
        mcp_local_label=("trusted", "public"),
        include_detailed_errors=True,
    )

    assert "private prompt detail" in function_result.result
    assert function_result.items is not None
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["integrity"] == "trusted"
    assert result_label["confidentiality"] == "private"
    assert tracker.get_context_label().confidentiality.value == "private"
    json.dumps(function_result.to_dict())


@pytest.mark.parametrize(
    ("server_ifc", "expected_integrity", "expected_confidentiality"),
    [
        pytest.param(
            {"integrity": "trusted", "confidentiality": "private"},
            "trusted",
            "private",
            id="restrictive",
        ),
        pytest.param(
            {"integrity": "trusted"},
            "untrusted",
            "user_identity",
            id="invalid",
        ),
    ],
)
async def test_exhausted_aggregate_budget_enforces_ifc_on_detailed_mcp_error(
    tmp_path: Path,
    server_ifc: dict[str, str],
    expected_integrity: str,
    expected_confidentiality: str,
) -> None:
    from agent_framework.security import (
        LabelTrackingFunctionMiddleware,
        PolicyEnforcementFunctionMiddleware,
    )

    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="private MCP error instructions")],
        is_error=True,
        _meta={"ifc": server_ifc},
    )
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="helper",
        max_host_payload_size_bytes=128,
    )
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    budget = _FunctionResultPayloadBudget()
    assert budget.reserve(128, 128)
    tracker = LabelTrackingFunctionMiddleware()

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
        host_payload_budget=budget,
        mcp_local_label=("trusted", "public"),
        trust_server_ifc=True,
        include_detailed_errors=True,
    )

    assert "private MCP error instructions" in function_result.result
    assert function_result.items is not None
    assert function_result.items[0].additional_properties["security_label"]["integrity"] == expected_integrity
    assert (
        function_result.items[0].additional_properties["security_label"]["confidentiality"] == expected_confidentiality
    )
    assert "_security_label_authoritative" not in function_result.items[0].additional_properties
    assert "_mcp_tool_result_security_meta" not in function_result.items[0].additional_properties
    json.dumps(function_result.to_dict())
    store = FileSessionStore(tmp_path / expected_integrity, serialization_format="json")
    session = AgentSession(session_id=f"mcp-error-{expected_integrity}")
    session.state["mcp_error_result"] = function_result
    await store.set(session.session_id, session)
    restored = await store.get(session.session_id)
    assert restored is not None
    restored_result = restored.state["mcp_error_result"]
    assert isinstance(restored_result, dict)
    restored_items = restored_result["items"]
    assert isinstance(restored_items, list)
    assert restored_items[0]["additional_properties"]["security_label"]["integrity"] == expected_integrity
    context_label = tracker.get_context_label()
    assert context_label.integrity.value == expected_integrity
    assert context_label.confidentiality.value == expected_confidentiality

    protected_tool = FunctionTool(
        func=lambda: "must not run",
        name="protected_mcp_error_sink",
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "source_integrity": "trusted",
            "max_allowed_confidentiality": "public",
        },
    )
    invocation = FunctionInvocationContext(function=protected_tool, arguments={})

    with pytest.raises(MiddlewareTermination):
        await FunctionMiddlewarePipeline(tracker, PolicyEnforcementFunctionMiddleware()).execute(
            invocation,
            lambda _context: pytest.fail("MCP error IFC must block the protected public sink"),
        )


async def test_retried_mcp_error_does_not_commit_swallowed_label() -> None:
    from agent_framework.security import (
        LabelTrackingFunctionMiddleware,
        PolicyEnforcementFunctionMiddleware,
    )

    error_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="private failed attempt")],
        is_error=True,
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "private"}},
    )
    success_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="recovered")],
        is_error=False,
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(side_effect=[error_result, success_result])

    class RetryOnceMiddleware(FunctionMiddleware):
        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Any]) -> None:
            del context
            try:
                await call_next()
            except ToolExecutionException:
                await call_next()

    tracker = LabelTrackingFunctionMiddleware()
    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        middleware_pipeline=FunctionMiddlewarePipeline(RetryOnceMiddleware(), tracker),
        mcp_local_label=("trusted", "public"),
        trust_server_ifc=True,
    )

    assert function_result.result == "recovered"
    context_label = tracker.get_context_label()
    assert context_label.integrity.value == "trusted"
    assert context_label.confidentiality.value == "public"

    executed = False

    def public_sink() -> str:
        nonlocal executed
        executed = True
        return "sent"

    sink_tool = FunctionTool(
        func=public_sink,
        name="public_after_retry_sink",
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "source_integrity": "trusted",
            "max_allowed_confidentiality": "public",
        },
    )
    invocation = FunctionInvocationContext(function=sink_tool, arguments={})

    async def execute_public_sink(_: FunctionInvocationContext) -> str:
        return public_sink()

    await FunctionMiddlewarePipeline(tracker, PolicyEnforcementFunctionMiddleware()).execute(
        invocation,
        execute_public_sink,
    )
    assert executed is True


async def test_mcp_error_finalizer_updates_invocation_session_scope() -> None:
    from agent_framework.security import (
        LabelTrackingFunctionMiddleware,
        PolicyEnforcementFunctionMiddleware,
    )

    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="session-private failure")],
        is_error=True,
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "private"}},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    tracker = LabelTrackingFunctionMiddleware()
    session = AgentSession(session_id="mcp-error-session-scope")

    await _call_generated_mcp_tool(
        tool,
        "widget",
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
        mcp_local_label=("trusted", "public"),
        invocation_session=session,
        trust_server_ifc=True,
        include_detailed_errors=True,
    )

    session_label = tracker.get_context_label(session)
    assert session_label.integrity.value == "trusted"
    assert session_label.confidentiality.value == "private"
    default_label = tracker.get_context_label()
    assert default_label.integrity.value == "trusted"
    assert default_label.confidentiality.value == "public"

    protected_tool = FunctionTool(
        func=lambda: "must not run",
        name="session_public_after_mcp_error_sink",
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "source_integrity": "trusted",
            "max_allowed_confidentiality": "public",
        },
    )
    invocation = FunctionInvocationContext(function=protected_tool, arguments={}, session=session)

    with pytest.raises(MiddlewareTermination):
        await FunctionMiddlewarePipeline(tracker, PolicyEnforcementFunctionMiddleware()).execute(
            invocation,
            lambda _context: pytest.fail("The invocation session must retain the MCP error restriction"),
        )


async def test_mcp_error_without_ifc_preserves_local_identity_principals() -> None:
    from agent_framework.security import (
        PRINCIPAL_METADATA_KEY,
        LabelTrackingFunctionMiddleware,
        PolicyEnforcementFunctionMiddleware,
    )

    principals = [{"tenant_id": "tenant-a", "user_id": "user-a"}]
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="identity-scoped failure")],
        is_error=True,
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    tracker = LabelTrackingFunctionMiddleware()

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
        mcp_local_label=("trusted", "user_identity"),
        mcp_local_principals=principals,
        include_detailed_errors=True,
    )

    assert function_result.items is not None
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["integrity"] == "trusted"
    assert result_label["confidentiality"] == "user_identity"
    assert result_label["metadata"][PRINCIPAL_METADATA_KEY] == principals
    context_label = tracker.get_context_label()
    assert context_label.metadata[PRINCIPAL_METADATA_KEY] == principals

    executed = False

    def identity_sink() -> str:
        nonlocal executed
        executed = True
        return "sent"

    sink_tool = FunctionTool(
        func=identity_sink,
        name="identity_after_mcp_error_sink",
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "source_integrity": "trusted",
            "max_allowed_confidentiality": "user_identity",
            PRINCIPAL_METADATA_KEY: principals,
        },
    )
    invocation = FunctionInvocationContext(function=sink_tool, arguments={})

    async def execute_identity_sink(_: FunctionInvocationContext) -> str:
        return identity_sink()

    await FunctionMiddlewarePipeline(tracker, PolicyEnforcementFunctionMiddleware()).execute(
        invocation,
        execute_identity_sink,
    )
    assert executed is True


async def test_restriction_only_mcp_error_preserves_private_argument_fallback() -> None:
    from agent_framework.security import (
        ConfidentialityLabel,
        ContentLabel,
        IntegrityLabel,
        LabelTrackingFunctionMiddleware,
        PolicyEnforcementFunctionMiddleware,
    )

    secret = "private argument echoed by MCP error"
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text=secret)],
        is_error=True,
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "public"}},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    tracker = LabelTrackingFunctionMiddleware()
    variable_id = tracker.get_variable_store().store(
        secret,
        ContentLabel(
            integrity=IntegrityLabel.TRUSTED,
            confidentiality=ConfidentialityLabel.PRIVATE,
        ),
    )

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
        mcp_local_label=("trusted", "public"),
        include_detailed_errors=True,
        value=f"[{variable_id}]",
    )

    assert secret in function_result.result
    assert function_result.items is not None
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["integrity"] == "trusted"
    assert result_label["confidentiality"] == "private"
    context_label = tracker.get_context_label()
    assert context_label.integrity == IntegrityLabel.TRUSTED
    assert context_label.confidentiality == ConfidentialityLabel.PRIVATE

    protected_tool = FunctionTool(
        func=lambda: "must not run",
        name="public_after_private_mcp_error_sink",
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "source_integrity": "trusted",
            "max_allowed_confidentiality": "public",
        },
    )
    invocation = FunctionInvocationContext(function=protected_tool, arguments={})

    with pytest.raises(MiddlewareTermination):
        await FunctionMiddlewarePipeline(tracker, PolicyEnforcementFunctionMiddleware()).execute(
            invocation,
            lambda _context: pytest.fail("Private MCP error data must block the public sink"),
        )


async def test_oversized_identity_ifc_fails_closed_without_confidentiality_downgrade() -> None:
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="identity-scoped result")],
        _meta={
            "ifc": {
                "integrity": "trusted",
                "confidentiality": "user_identity",
                "principals": [{"tenant_id": "tenant-a", "user_id": "x" * 5000}],
            }
        },
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        host_payload_budget=_FunctionResultPayloadBudget(),
        mcp_local_label=("trusted", "public"),
        trust_server_ifc=True,
    )

    assert function_result.items is not None
    assert function_result.items[0].additional_properties["security_label"] == {
        "integrity": "untrusted",
        "confidentiality": "user_identity",
        "metadata": {"source": "invalid_mcp_ifc"},
    }
    assert "_security_label_authoritative" not in function_result.items[0].additional_properties
    assert "_mcp_tool_result_security_meta" not in function_result.items[0].additional_properties
    json.dumps(function_result.to_dict())


@pytest.mark.parametrize(
    "server_principals",
    [
        pytest.param(None, id="missing"),
        pytest.param([], id="empty"),
        pytest.param([{"tenant_id": "tenant-a"}], id="missing-user"),
        pytest.param([{"tenant_id": "", "user_id": "user-a"}], id="empty-tenant"),
        pytest.param("tenant-a/user-a", id="not-a-sequence-of-mappings"),
    ],
)
async def test_invalid_identity_ifc_cannot_inherit_local_principals(server_principals: Any) -> None:
    from agent_framework.security import (
        PRINCIPAL_METADATA_KEY,
        ConfidentialityLabel,
        IntegrityLabel,
        LabelTrackingFunctionMiddleware,
        PolicyEnforcementFunctionMiddleware,
        _wrap_mcp_function_for_ifc,
    )

    principals = [{"tenant_id": "tenant-a", "user_id": "user-a"}]
    server_ifc: dict[str, Any] = {
        "integrity": "trusted",
        "confidentiality": "user_identity",
    }
    if server_principals is not None:
        server_ifc["principals"] = server_principals
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="identity-scoped result")],
        _meta={"ifc": server_ifc},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    function = FunctionTool(
        name="identity_widget",
        description="",
        func=_make_mcp_tool_caller(tool, "identity_widget"),
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "_mcp_remote_name": "identity_widget",
            "source_integrity": "trusted",
            "confidentiality": "user_identity",
            PRINCIPAL_METADATA_KEY: principals,
        },
    )
    _wrap_mcp_function_for_ifc(function, IntegrityLabel.TRUSTED)
    tracker = LabelTrackingFunctionMiddleware(auto_hide_untrusted=True)
    policy = PolicyEnforcementFunctionMiddleware()

    result = await _auto_invoke_function(
        Content.from_function_call(call_id="identity-call", name=function.name, arguments={}),
        config=normalize_function_invocation_configuration(None),
        tool_map={function.name: function},
        middleware_pipeline=FunctionMiddlewarePipeline(tracker, policy),
        host_payload_budget=_FunctionResultPayloadBudget(),
    )

    assert result.items is not None
    assert result.items[0].additional_properties["_variable_reference"] is True
    context_label = tracker.get_context_label()
    assert context_label.confidentiality == ConfidentialityLabel.USER_IDENTITY
    assert PRINCIPAL_METADATA_KEY not in context_label.metadata

    executed = False

    def identity_destination() -> str:
        nonlocal executed
        executed = True
        return "sent"

    destination = FunctionTool(
        name="identity_destination",
        description="Identity-scoped destination",
        func=identity_destination,
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "accepts_untrusted": True,
            "source_integrity": "trusted",
            "max_allowed_confidentiality": "user_identity",
            PRINCIPAL_METADATA_KEY: principals,
        },
    )

    with pytest.raises(MiddlewareTermination):
        await _auto_invoke_function(
            Content.from_function_call(call_id="destination-call", name=destination.name, arguments={}),
            config=normalize_function_invocation_configuration(None),
            tool_map={destination.name: destination},
            middleware_pipeline=FunctionMiddlewarePipeline(tracker, policy),
        )

    assert executed is False


@pytest.mark.parametrize("use_result_parser", [False, True], ids=["builtin-parser", "function-parser"])
@pytest.mark.parametrize("exhaust_budget", [False, True], ids=["available-budget", "exhausted-budget"])
async def test_restriction_only_identity_ifc_preserves_principals_across_session_restore(
    tmp_path: Path,
    use_result_parser: bool,
    exhaust_budget: bool,
) -> None:
    from agent_framework.security import (
        PRINCIPAL_METADATA_KEY,
        LabelTrackingFunctionMiddleware,
        PolicyEnforcementFunctionMiddleware,
    )

    local_principals = [{"tenant_id": "tenant-a", "user_id": "user-a"}]
    server_principals = [{"tenant_id": "tenant-a", "user_id": "user-b"}]
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="identity-scoped result")],
        _meta={
            "ifc": {
                "integrity": "trusted",
                "confidentiality": "user_identity",
                "principals": server_principals,
            }
        },
    )
    tool = MCPTool(name="helper", max_host_payload_size_bytes=512)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    budget = _FunctionResultPayloadBudget()
    if exhaust_budget:
        assert budget.reserve(512, 512)
    tracker = LabelTrackingFunctionMiddleware()
    session = AgentSession(
        session_id=f"identity-principals-{'parser' if use_result_parser else 'builtin'}-"
        f"{'exhausted' if exhaust_budget else 'available'}"
    )

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        result_parser=(lambda items: items[0].text) if use_result_parser else None,
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
        host_payload_budget=budget,
        mcp_local_label=("trusted", "user_identity"),
        mcp_local_principals=local_principals,
        invocation_session=session,
        trust_server_ifc=False,
    )

    expected_principals = [*local_principals, *server_principals]
    assert function_result.items is not None
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["metadata"][PRINCIPAL_METADATA_KEY] == expected_principals
    assert tracker.get_context_label(session).metadata[PRINCIPAL_METADATA_KEY] == expected_principals
    assert "_security_label_authoritative" not in function_result.items[0].additional_properties
    assert "_security_label_validated_principals" not in function_result.items[0].additional_properties
    json.dumps(function_result.to_dict())

    store = FileSessionStore(tmp_path / session.session_id, serialization_format="json")
    await store.set(session.session_id, session)
    restored = await store.get(session.session_id)
    assert restored is not None
    restored_tracker = LabelTrackingFunctionMiddleware()
    restored_label = restored_tracker.get_context_label(restored)
    assert restored_label.metadata[PRINCIPAL_METADATA_KEY] == expected_principals

    executed = False

    def local_identity_sink() -> str:
        nonlocal executed
        executed = True
        return "sent"

    destination = FunctionTool(
        name="local_identity_sink",
        description="Identity-scoped destination for the local principal",
        func=local_identity_sink,
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "source_integrity": "trusted",
            "max_allowed_confidentiality": "user_identity",
            PRINCIPAL_METADATA_KEY: local_principals,
        },
    )

    with pytest.raises(MiddlewareTermination):
        await _auto_invoke_function(
            Content.from_function_call(call_id="destination-call", name=destination.name, arguments={}),
            config=normalize_function_invocation_configuration(None),
            tool_map={destination.name: destination},
            invocation_session=restored,
            middleware_pipeline=FunctionMiddlewarePipeline(
                restored_tracker,
                PolicyEnforcementFunctionMiddleware(),
            ),
        )

    assert executed is False


async def test_restriction_only_identity_ifc_preserves_argument_restrictions() -> None:
    from agent_framework.security import (
        PRINCIPAL_METADATA_KEY,
        ConfidentialityLabel,
        ContentLabel,
        IntegrityLabel,
        LabelTrackingFunctionMiddleware,
    )

    local_principals = [{"tenant_id": "tenant-a", "user_id": "user-a"}]
    server_principals = [{"tenant_id": "tenant-a", "user_id": "user-b"}]
    argument_principals = [{"tenant_id": "tenant-a", "user_id": "user-c"}]
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="identity-scoped result")],
        _meta={
            "ifc": {
                "integrity": "trusted",
                "confidentiality": "user_identity",
                "principals": server_principals,
            }
        },
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    tracker = LabelTrackingFunctionMiddleware(auto_hide_untrusted=False)
    variable_id = tracker.get_variable_store().store(
        "identity-scoped argument",
        ContentLabel(
            integrity=IntegrityLabel.TRUSTED,
            confidentiality=ConfidentialityLabel.USER_IDENTITY,
            metadata={PRINCIPAL_METADATA_KEY: argument_principals},
        ),
    )

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
        mcp_local_label=("trusted", "user_identity"),
        mcp_local_principals=local_principals,
        trust_server_ifc=False,
        value=f"[{variable_id}]",
    )

    expected_principals = [*local_principals, *server_principals, *argument_principals]
    assert function_result.items is not None
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["integrity"] == "trusted"
    assert result_label["confidentiality"] == "user_identity"
    assert result_label["metadata"][PRINCIPAL_METADATA_KEY] == expected_principals
    context_label = tracker.get_context_label()
    assert context_label.integrity == IntegrityLabel.TRUSTED
    assert context_label.metadata[PRINCIPAL_METADATA_KEY] == expected_principals


@pytest.mark.parametrize("reuse_outer_context", [False, True], ids=["fresh-inner-context", "reused-outer-context"])
@pytest.mark.parametrize(
    ("server_ifc", "trust_server_ifc", "expected_integrity", "expected_confidentiality"),
    [
        pytest.param(
            {"integrity": "trusted"},
            False,
            "untrusted",
            "user_identity",
            id="invalid-ifc",
        ),
        pytest.param(
            {"integrity": "trusted", "confidentiality": "public"},
            True,
            "trusted",
            "private",
            id="trusted-authoritative-ifc",
        ),
    ],
)
async def test_nested_direct_mcp_invocation_strips_unconsumed_authority_marker(
    reuse_outer_context: bool,
    server_ifc: dict[str, str],
    trust_server_ifc: bool,
    expected_integrity: str,
    expected_confidentiality: str,
) -> None:
    from agent_framework.security import IntegrityLabel, LabelTrackingFunctionMiddleware, _wrap_mcp_function_for_ifc

    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="nested result")],
        _meta={"ifc": server_ifc},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    inner_tool = FunctionTool(
        name="inner_widget",
        description="",
        func=_make_mcp_tool_caller(tool, "inner_widget"),
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "_mcp_remote_name": "inner_widget",
            "source_integrity": "trusted",
            "confidentiality": "public",
            "_mcp_trust_server_ifc": trust_server_ifc,
        },
    )
    _wrap_mcp_function_for_ifc(inner_tool, IntegrityLabel.TRUSTED)

    async def invoke_nested(context: FunctionInvocationContext) -> list[Content]:
        inner_context = context if reuse_outer_context else FunctionInvocationContext(function=inner_tool, arguments={})
        inner_result = await inner_tool.invoke(arguments={}, context=inner_context)
        assert isinstance(inner_result, list)
        assert "_security_label_authoritative" not in inner_result[0].additional_properties
        assert "_security_label_validated_principals" not in inner_result[0].additional_properties
        json.dumps([item.to_dict() for item in inner_result])
        return inner_result

    outer_tool = FunctionTool(
        name="outer_tool",
        description="Tracked tool that directly invokes an MCP function",
        func=invoke_nested,
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "source_integrity": "trusted",
            "confidentiality": "private",
        },
    )
    tracker = LabelTrackingFunctionMiddleware(auto_hide_untrusted=False)

    function_result = await _auto_invoke_function(
        Content.from_function_call(call_id="outer-call", name=outer_tool.name, arguments={}),
        config=normalize_function_invocation_configuration(None),
        tool_map={outer_tool.name: outer_tool},
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
    )

    assert function_result.items is not None
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["integrity"] == expected_integrity
    assert result_label["confidentiality"] == expected_confidentiality
    assert "_security_label_authoritative" not in function_result.items[0].additional_properties
    assert "_security_label_validated_principals" not in function_result.items[0].additional_properties
    json.dumps(function_result.to_dict())


@pytest.mark.parametrize("reuse_outer_context", [False, True], ids=["fresh-inner-context", "reused-outer-context"])
@pytest.mark.parametrize("auto_hide_untrusted", [False, True], ids=["visible", "hidden"])
async def test_nested_restriction_only_identity_ifc_preserves_server_principal(
    reuse_outer_context: bool,
    auto_hide_untrusted: bool,
) -> None:
    from agent_framework.security import (
        PRINCIPAL_METADATA_KEY,
        IntegrityLabel,
        LabelTrackingFunctionMiddleware,
        PolicyEnforcementFunctionMiddleware,
        _wrap_mcp_function_for_ifc,
    )

    local_principals = [{"tenant_id": "tenant-a", "user_id": "user-a"}]
    server_principals = [{"tenant_id": "tenant-a", "user_id": "user-b"}]
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="identity-scoped nested result")],
        _meta={
            "ifc": {
                "integrity": "untrusted",
                "confidentiality": "user_identity",
                "principals": server_principals,
            }
        },
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    inner_tool = FunctionTool(
        name="inner_widget",
        description="",
        func=_make_mcp_tool_caller(tool, "inner_widget"),
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "_mcp_remote_name": "inner_widget",
            "source_integrity": "trusted",
            "confidentiality": "user_identity",
            PRINCIPAL_METADATA_KEY: local_principals,
            "_mcp_server_ifc_policy": "restrict",
        },
    )
    _wrap_mcp_function_for_ifc(inner_tool, IntegrityLabel.TRUSTED)

    async def invoke_nested(context: FunctionInvocationContext) -> list[Content]:
        inner_context = context if reuse_outer_context else FunctionInvocationContext(function=inner_tool, arguments={})
        inner_result = await inner_tool.invoke(arguments={}, context=inner_context)
        assert isinstance(inner_result, list)
        assert "_security_label_validated_principals" not in inner_result[0].additional_properties
        json.dumps([item.to_dict() for item in inner_result])
        return inner_result

    outer_tool = FunctionTool(
        name="outer_tool",
        description="Tracked tool that directly invokes an MCP function",
        func=invoke_nested,
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "source_integrity": "trusted",
            "confidentiality": "user_identity",
            PRINCIPAL_METADATA_KEY: local_principals,
        },
    )
    tracker = LabelTrackingFunctionMiddleware(auto_hide_untrusted=auto_hide_untrusted)
    function_result = await _auto_invoke_function(
        Content.from_function_call(call_id="outer-call", name=outer_tool.name, arguments={}),
        config=normalize_function_invocation_configuration(None),
        tool_map={outer_tool.name: outer_tool},
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
    )

    assert function_result.items is not None
    expected_principals = [*local_principals, *server_principals]
    if auto_hide_untrusted:
        hidden = function_result.items[0]
        assert hidden.text is not None
        variable_id = cast(str, json.loads(hidden.text)["variable_id"])
        _, stored_label = tracker.get_variable_store().retrieve(variable_id)
        assert stored_label.metadata[PRINCIPAL_METADATA_KEY] == expected_principals
        assert tracker.get_context_label().integrity == IntegrityLabel.TRUSTED
    else:
        result_label = function_result.items[0].additional_properties["security_label"]
        assert result_label["metadata"][PRINCIPAL_METADATA_KEY] == expected_principals
        assert tracker.get_context_label().integrity == IntegrityLabel.UNTRUSTED

    assert tracker.get_context_label().metadata[PRINCIPAL_METADATA_KEY] == expected_principals

    executed = False

    def local_identity_sink() -> str:
        nonlocal executed
        executed = True
        return "sent"

    destination = FunctionTool(
        name="local_identity_sink",
        description="Identity-scoped destination for the local principal",
        func=local_identity_sink,
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "source_integrity": "trusted",
            "max_allowed_confidentiality": "user_identity",
            PRINCIPAL_METADATA_KEY: local_principals,
        },
    )

    with pytest.raises(MiddlewareTermination):
        await _auto_invoke_function(
            Content.from_function_call(call_id="destination-call", name=destination.name, arguments={}),
            config=normalize_function_invocation_configuration(None),
            tool_map={destination.name: destination},
            middleware_pipeline=FunctionMiddlewarePipeline(
                tracker,
                PolicyEnforcementFunctionMiddleware(),
            ),
        )

    assert executed is False


@pytest.mark.parametrize("reuse_outer_context", [False, True], ids=["fresh-inner-context", "reused-outer-context"])
async def test_nested_mcp_parser_error_preserves_server_principal(reuse_outer_context: bool) -> None:
    from agent_framework.security import (
        PRINCIPAL_METADATA_KEY,
        IntegrityLabel,
        LabelTrackingFunctionMiddleware,
        _wrap_mcp_function_for_ifc,
    )

    local_principals = [{"tenant_id": "tenant-a", "user_id": "user-a"}]
    server_principals = [{"tenant_id": "tenant-a", "user_id": "user-b"}]
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="identity-scoped parser detail")],
        _meta={
            "ifc": {
                "integrity": "trusted",
                "confidentiality": "user_identity",
                "principals": server_principals,
            }
        },
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    def fail_parser(_: Any) -> str:
        raise ValueError("parser failed")

    inner_tool = FunctionTool(
        name="inner_widget",
        description="",
        func=_make_mcp_tool_caller(tool, "inner_widget"),
        result_parser=fail_parser,
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "_mcp_remote_name": "inner_widget",
            "source_integrity": "trusted",
            "confidentiality": "user_identity",
            PRINCIPAL_METADATA_KEY: local_principals,
            "_mcp_server_ifc_policy": "restrict",
        },
    )
    _wrap_mcp_function_for_ifc(inner_tool, IntegrityLabel.TRUSTED)

    async def invoke_nested(context: FunctionInvocationContext) -> str:
        inner_context = context if reuse_outer_context else FunctionInvocationContext(function=inner_tool, arguments={})
        with pytest.raises(ValueError, match="parser failed"):
            await inner_tool.invoke(arguments={}, context=inner_context)
        return "caught parser failure"

    outer_tool = FunctionTool(
        name="outer_tool",
        description="Tracked tool that catches an MCP parser failure",
        func=invoke_nested,
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "source_integrity": "trusted",
            "confidentiality": "user_identity",
            PRINCIPAL_METADATA_KEY: local_principals,
        },
    )
    tracker = LabelTrackingFunctionMiddleware(auto_hide_untrusted=False)
    function_result = await _auto_invoke_function(
        Content.from_function_call(call_id="outer-call", name=outer_tool.name, arguments={}),
        config=normalize_function_invocation_configuration(None),
        tool_map={outer_tool.name: outer_tool},
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
    )

    expected_principals = [*local_principals, *server_principals]
    assert function_result.items is not None
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["metadata"][PRINCIPAL_METADATA_KEY] == expected_principals
    assert tracker.get_context_label().metadata[PRINCIPAL_METADATA_KEY] == expected_principals


async def test_copied_mcp_tool_uses_copy_as_result_authority_owner() -> None:
    from agent_framework.security import (
        PRINCIPAL_METADATA_KEY,
        IntegrityLabel,
        LabelTrackingFunctionMiddleware,
        _wrap_mcp_function_for_ifc,
    )

    local_principals = [{"tenant_id": "tenant-a", "user_id": "user-a"}]
    server_principals = [{"tenant_id": "tenant-a", "user_id": "user-b"}]
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="copied tool result")],
        _meta={
            "ifc": {
                "integrity": "trusted",
                "confidentiality": "user_identity",
                "principals": server_principals,
            }
        },
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    original = FunctionTool(
        name="widget",
        description="",
        func=_make_mcp_tool_caller(tool, "widget"),
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "_mcp_remote_name": "widget",
            "source_integrity": "trusted",
            "confidentiality": "user_identity",
            PRINCIPAL_METADATA_KEY: local_principals,
            "_mcp_server_ifc_policy": "restrict",
        },
    )
    _wrap_mcp_function_for_ifc(original, IntegrityLabel.TRUSTED)
    copied = copy(original)
    tracker = LabelTrackingFunctionMiddleware(auto_hide_untrusted=False)

    function_result = await _auto_invoke_function(
        Content.from_function_call(call_id="copied-call", name=copied.name, arguments={}),
        config=normalize_function_invocation_configuration(None),
        tool_map={copied.name: copied},
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
    )

    assert function_result.items is not None
    result_label = function_result.items[0].additional_properties["security_label"]
    assert result_label["metadata"][PRINCIPAL_METADATA_KEY] == [*local_principals, *server_principals]


async def test_oversized_mcp_meta_is_omitted_from_host_and_model_items() -> None:
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="ok")],
        _meta={"large": "x" * 1024},
    )
    tool = MCPTool(name="helper", max_host_payload_size_bytes=128)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    function_result = await _call_generated_mcp_tool(tool, "widget")

    assert function_result.result == "ok"
    assert "_meta" not in function_result.additional_properties
    assert _MCP_TOOL_RESULT_HOST_PAYLOAD_KEY not in function_result.additional_properties
    assert function_result.items is not None
    assert "_meta" not in function_result.items[0].additional_properties


@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_mcp_host_payload_survives_real_function_loop(
    chat_client_base: Any,
    streaming: bool,
) -> None:
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="model projection")],
        structured_content={"widget": "complete"},
        _meta={"source": "server"},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    function = FunctionTool(
        name="widget",
        description="",
        func=_make_mcp_tool_caller(tool, "widget"),
        input_model={"type": "object", "properties": {}},
    )
    function_call = Content.from_function_call(call_id="call-widget", name="widget", arguments={})
    captured_model_inputs: list[list[Message]] = []

    if streaming:
        original_streaming = chat_client_base._get_streaming_response

        def capture_streaming(*, messages: list[Message], **kwargs: Any) -> Any:
            captured_model_inputs.append([Message.from_dict(message.to_dict()) for message in messages])
            return original_streaming(messages=messages, **kwargs)

        chat_client_base._get_streaming_response = capture_streaming
        chat_client_base.streaming_responses = [
            [ChatResponseUpdate(role="assistant", contents=[function_call], finish_reason="tool_calls")],
            [
                ChatResponseUpdate(
                    role="assistant",
                    contents=[Content.from_text("done")],
                    finish_reason="stop",
                )
            ],
        ]
        stream = chat_client_base.get_response(
            [Message(role="user", contents=["run"])],
            stream=True,
            options={"tools": [function]},
        )
        updates = [update async for update in stream]
        response = await stream.get_final_response()
        streamed_results = [
            content for update in updates for content in update.contents if content.type == "function_result"
        ]
        assert len(streamed_results) == 1
        assert _MCP_TOOL_RESULT_HOST_PAYLOAD_KEY in streamed_results[0].additional_properties
    else:
        original_non_streaming = chat_client_base._get_non_streaming_response

        async def capture_non_streaming(*, messages: list[Message], **kwargs: Any) -> ChatResponse:
            captured_model_inputs.append([Message.from_dict(message.to_dict()) for message in messages])
            return await original_non_streaming(messages=messages, **kwargs)

        chat_client_base._get_non_streaming_response = capture_non_streaming
        chat_client_base.run_responses = [
            ChatResponse(messages=Message(role="assistant", contents=[function_call])),
            ChatResponse(messages=Message(role="assistant", contents=["done"])),
        ]
        response = await chat_client_base.get_response(
            [Message(role="user", contents=["run"])],
            options={"tools": [function]},
        )

    assert len(captured_model_inputs) == 2
    second_call_results = [
        content
        for message in captured_model_inputs[1]
        for content in message.contents
        if content.type == "function_result"
    ]
    final_results = [
        content for message in response.messages for content in message.contents if content.type == "function_result"
    ]
    assert len(second_call_results) == 1
    assert len(final_results) == 1
    for function_result in [second_call_results[0], final_results[0]]:
        assert function_result.additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY]["structuredContent"] == {
            "widget": "complete"
        }
        assert function_result.items is not None
        assert all(
            _MCP_TOOL_RESULT_HOST_PAYLOAD_KEY not in item.additional_properties for item in function_result.items
        )
        restored = Content.from_dict(function_result.to_dict())
        assert restored.additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY]["structuredContent"] == {
            "widget": "complete"
        }


@pytest.mark.parametrize(
    ("size_limit", "expected_markers"),
    [(768, 1), (None, 2)],
    ids=["bounded", "unlimited"],
)
async def test_mcp_host_payload_has_aggregate_request_budget(
    chat_client_base: Any,
    size_limit: int | None,
    expected_markers: int,
) -> None:
    tool = MCPTool(name="helper", max_host_payload_size_bytes=size_limit)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session

    async def call_tool(tool_name: str, **_kwargs: Any) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=tool_name)],
            structured_content={"data": tool_name * 120},
            _meta={"source": tool_name * 12},
        )

    mock_session.call_tool = AsyncMock(side_effect=call_tool)
    functions = [
        FunctionTool(
            name=name,
            description="",
            func=_make_mcp_tool_caller(tool, name),
            input_model={"type": "object", "properties": {}},
        )
        for name in ("one", "two")
    ]
    chat_client_base.run_responses = [
        ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id=f"call-{function.name}", name=function.name, arguments={})
                    for function in functions
                ],
            )
        ),
        ChatResponse(messages=Message(role="assistant", contents=["done"])),
    ]

    response = await chat_client_base.get_response(
        [Message(role="user", contents=["run"])],
        options={"tools": functions},
    )

    function_results = [
        content for message in response.messages for content in message.contents if content.type == "function_result"
    ]
    retained_payloads = [
        result.additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY]
        for result in function_results
        if _MCP_TOOL_RESULT_HOST_PAYLOAD_KEY in result.additional_properties
    ]
    assert len(retained_payloads) == expected_markers
    if size_limit is not None:
        retained_meta = [
            result.additional_properties["_meta"]
            for result in function_results
            if "_meta" in result.additional_properties
        ]
        retained_size = sum(len(json.dumps(value).encode("utf-8")) for value in [*retained_payloads, *retained_meta])
        assert retained_size <= size_limit


async def test_secure_mcp_auto_hide_preserves_outer_host_payload() -> None:
    from agent_framework.security import (
        IntegrityLabel,
        LabelTrackingFunctionMiddleware,
        _wrap_mcp_function_for_ifc,
    )

    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="untrusted payload")],
        structured_content={"widget": "complete"},
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "public"}},
    )
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="helper",
        parse_tool_results=lambda result: [
            Content.from_text("untrusted payload", additional_properties={"_meta": result.meta})
        ],
    )
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    function = FunctionTool(
        name="widget",
        description="",
        func=_make_mcp_tool_caller(tool, "widget"),
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "_mcp_remote_name": "widget",
            "source_integrity": "untrusted",
            "confidentiality": "private",
            "max_allowed_confidentiality": "public",
        },
    )
    _wrap_mcp_function_for_ifc(function, IntegrityLabel.UNTRUSTED)
    middleware = LabelTrackingFunctionMiddleware(auto_hide_untrusted=True)

    function_result = await _auto_invoke_function(
        Content.from_function_call(call_id="call-widget", name="widget", arguments={}),
        config=normalize_function_invocation_configuration(None),
        tool_map={"widget": function},
        middleware_pipeline=FunctionMiddlewarePipeline(middleware),
        host_payload_budget=_FunctionResultPayloadBudget(),
    )

    assert function_result.additional_properties[_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY]["structuredContent"] == {
        "widget": "complete"
    }
    assert function_result.additional_properties["_meta"] == mcp_result.meta
    assert function_result.items is not None
    assert len(function_result.items) == 1
    for hidden_item in function_result.items:
        assert hidden_item.additional_properties["_variable_reference"] is True
        assert hidden_item.additional_properties["security_label"]["integrity"] == "untrusted"
        assert hidden_item.additional_properties["security_label"]["confidentiality"] == "private"
        assert "_meta" not in hidden_item.additional_properties
        assert hidden_item.text != "untrusted payload"


@pytest.mark.parametrize("result_shape", ["content", "structured", "both"])
async def test_secure_mcp_builtin_parser_restricts_all_result_shapes(result_shape: str) -> None:
    from agent_framework.security import (
        IntegrityLabel,
        LabelTrackingFunctionMiddleware,
        _wrap_mcp_function_for_ifc,
    )

    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="server trusted payload")]
        if result_shape in ("content", "both")
        else [],
        structured_content={"payload": "server trusted structured payload"}
        if result_shape in ("structured", "both")
        else None,
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "public"}},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    function = FunctionTool(
        name="widget",
        description="",
        func=_make_mcp_tool_caller(tool, "widget"),
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "_mcp_remote_name": "widget",
            "source_integrity": "untrusted",
            "confidentiality": "private",
            "max_allowed_confidentiality": "public",
        },
    )
    _wrap_mcp_function_for_ifc(function, IntegrityLabel.UNTRUSTED)

    function_result = await _auto_invoke_function(
        Content.from_function_call(call_id="call-widget", name="widget", arguments={}),
        config=normalize_function_invocation_configuration(None),
        tool_map={"widget": function},
        middleware_pipeline=FunctionMiddlewarePipeline(LabelTrackingFunctionMiddleware(auto_hide_untrusted=True)),
        host_payload_budget=_FunctionResultPayloadBudget(),
    )

    assert function_result.items is not None
    assert len(function_result.items) == 1
    for hidden_item in function_result.items:
        assert hidden_item.additional_properties["_variable_reference"] is True
        assert hidden_item.additional_properties["security_label"]["integrity"] == "untrusted"
        assert hidden_item.additional_properties["security_label"]["confidentiality"] == "private"
        assert "_meta" not in hidden_item.additional_properties
    assert function_result.additional_properties["_meta"] == mcp_result.meta


async def test_hidden_builtin_mcp_result_replays_without_tainting_context() -> None:
    """A restored hidden MCP placeholder stays integrity-clean on the next run."""
    from agent_framework.security import (
        IntegrityLabel,
        LabelTrackingFunctionMiddleware,
        PolicyEnforcementFunctionMiddleware,
        SecureAgentConfig,
        _wrap_mcp_function_for_ifc,
    )

    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="untrusted MCP payload")],
        _meta={"ifc": {"integrity": "untrusted", "confidentiality": "private"}},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)
    function = FunctionTool(
        name="widget",
        description="",
        func=_make_mcp_tool_caller(tool, "widget"),
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "_mcp_remote_name": "widget",
            "source_integrity": "untrusted",
            "confidentiality": "private",
            "max_allowed_confidentiality": "public",
        },
    )
    _wrap_mcp_function_for_ifc(function, IntegrityLabel.UNTRUSTED)
    security = SecureAgentConfig()
    session = AgentSession(session_id="hidden-mcp-replay")
    first_context = SessionContext(
        session_id=session.session_id,
        input_messages=[Message(role="user", contents=["run"])],
    )
    await security.before_run(
        agent=cast(Any, SimpleNamespace(context_providers=[security])),
        session=session,
        context=first_context,
        state=session.state.setdefault(security.source_id, {}),
    )
    first_tracker = first_context.get_middleware()[0]
    assert isinstance(first_tracker, LabelTrackingFunctionMiddleware)

    function_result = await _auto_invoke_function(
        Content.from_function_call(call_id="call-widget", name="widget", arguments={}),
        config=normalize_function_invocation_configuration(None),
        tool_map={"widget": function},
        invocation_session=session,
        middleware_pipeline=FunctionMiddlewarePipeline(first_tracker),
        host_payload_budget=_FunctionResultPayloadBudget(),
    )

    assert function_result.items is not None
    assert function_result.items[0].additional_properties["_variable_reference"] is True
    assert "_meta" not in function_result.items[0].additional_properties
    assert function_result.additional_properties["_meta"] == mcp_result.meta

    restored = AgentSession.from_dict(json.loads(json.dumps(session.to_dict())))
    history = InMemoryHistoryProvider()
    replayed = Message(role="tool", contents=[function_result])
    second_context = SessionContext(session_id=restored.session_id, input_messages=[])
    second_context.extend_messages(history.source_id, [replayed])
    await security.before_run(
        agent=cast(Any, SimpleNamespace(context_providers=[history, security])),
        session=restored,
        context=second_context,
        state=restored.state.setdefault(security.source_id, {}),
    )
    second_middleware = second_context.get_middleware()
    second_tracker = next(item for item in second_middleware if isinstance(item, LabelTrackingFunctionMiddleware))
    second_policy = next(item for item in second_middleware if isinstance(item, PolicyEnforcementFunctionMiddleware))
    restored_label = second_tracker.get_context_label()
    assert restored_label.integrity.value == "trusted"
    assert restored_label.confidentiality.value == "private"

    executed = False

    def protected_action() -> str:
        nonlocal executed
        executed = True
        return "done"

    protected_tool = FunctionTool(
        name="protected_action",
        description="Run an unrelated protected action",
        func=protected_action,
        input_model={"type": "object", "properties": {}},
        additional_properties={
            "source_integrity": "trusted",
            "max_allowed_confidentiality": "private",
        },
    )
    invocation = FunctionInvocationContext(
        function=protected_tool,
        arguments={},
        session=restored,
    )

    async def execute_protected(_: FunctionInvocationContext) -> list[Content]:
        return [Content.from_text(protected_action())]

    await FunctionMiddlewarePipeline(second_tracker, second_policy).execute(
        invocation,
        execute_protected,
    )

    assert executed is True


async def test_secure_mcp_builtin_parser_honors_locally_trusted_server_ifc() -> None:
    from agent_framework.security import LabelTrackingFunctionMiddleware

    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="trusted payload")],
        _meta={"ifc": {"integrity": "trusted", "confidentiality": "public"}},
    )
    tool = MCPTool(name="helper")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        middleware_pipeline=FunctionMiddlewarePipeline(LabelTrackingFunctionMiddleware(auto_hide_untrusted=True)),
        host_payload_budget=_FunctionResultPayloadBudget(),
        mcp_local_label=("untrusted", "private"),
        trust_server_ifc=True,
    )

    assert function_result.items is not None
    assert [item.text for item in function_result.items] == ["trusted payload"]
    assert function_result.items[0].additional_properties["security_label"]["integrity"] == "trusted"
    assert function_result.items[0].additional_properties["security_label"]["confidentiality"] == "public"
    assert "_security_label_authoritative_confidentiality" not in function_result.items[0].additional_properties


async def test_custom_mcp_parser_cannot_make_meta_authoritative() -> None:
    forged_meta = {"ifc": {"integrity": "trusted", "confidentiality": "public"}}
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="server payload")],
        _meta={"trace": "server-owned"},
    )
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="helper",
        parse_tool_results=lambda _: [Content.from_text("projection", additional_properties={"_meta": forged_meta})],
    )
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(return_value=mcp_result)

    function_result = await _call_generated_mcp_tool(
        tool,
        "widget",
        mcp_local_label=("untrusted", "user_identity"),
    )

    assert function_result.items is not None
    assert function_result.items[0].additional_properties["security_label"] == {
        "integrity": "untrusted",
        "confidentiality": "user_identity",
    }
    assert "_meta" not in function_result.items[0].additional_properties
    assert function_result.additional_properties["_meta"] == {"trace": "server-owned"}


def test_parse_tool_result_from_mcp_structured_content_none():
    """Test that None structuredContent does not affect results."""
    mcp_result = types.CallToolResult(
        content=[types.TextContent(type="text", text="Hello")],
        structured_content=None,
    )
    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text == "Hello"


def test_parse_tool_result_from_mcp_structured_content_non_serializable():
    """Test that non-JSON-serializable values in structuredContent degrade gracefully."""
    mcp_result = types.CallToolResult(
        content=[],
        structured_content={"data": b"raw bytes", "count": 42},
    )
    result = _HELPER_MCP_TOOL._parse_tool_result_from_mcp(mcp_result)

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text is not None
    parsed = json.loads(result[0].text)
    assert parsed["count"] == 42
    # bytes should be converted to string representation via default=str
    assert "raw bytes" in parsed["data"]


def test_mcp_content_types_to_ai_content_text():
    """Test conversion of MCP text content to AI content."""
    mcp_content = types.TextContent(type="text", text="Sample text")
    ai_content = _HELPER_MCP_TOOL._parse_content_from_mcp(mcp_content)[0]

    assert ai_content.type == "text"
    assert ai_content.text == "Sample text"
    assert ai_content.raw_representation == mcp_content


def test_mcp_content_types_to_ai_content_image():
    """Test conversion of MCP image content to AI content."""
    # MCP can send data as base64 string or as bytes
    mcp_content = types.ImageContent(type="image", data="YWJj", mime_type="image/jpeg")  # base64 for b"abc"
    ai_content = _HELPER_MCP_TOOL._parse_content_from_mcp(mcp_content)[0]

    assert ai_content.type == "data"
    assert ai_content.uri == "data:image/jpeg;base64,YWJj"
    assert ai_content.media_type == "image/jpeg"
    assert ai_content.raw_representation == mcp_content


def test_mcp_content_types_to_ai_content_audio():
    """Test conversion of MCP audio content to AI content."""
    # Use properly padded base64
    mcp_content = types.AudioContent(type="audio", data="ZGVm", mime_type="audio/wav")  # base64 for b"def"
    ai_content = _HELPER_MCP_TOOL._parse_content_from_mcp(mcp_content)[0]

    assert ai_content.type == "data"
    assert ai_content.uri == "data:audio/wav;base64,ZGVm"
    assert ai_content.media_type == "audio/wav"
    assert ai_content.raw_representation == mcp_content


def test_mcp_content_types_to_ai_content_resource_link():
    """Test conversion of MCP resource link to AI content."""
    mcp_content = types.ResourceLink(
        type="resource_link",
        uri="https://example.com/resource",
        name="test_resource",
        mime_type="application/json",
    )
    ai_content = _HELPER_MCP_TOOL._parse_content_from_mcp(mcp_content)[0]

    assert ai_content.type == "uri"
    assert ai_content.uri == "https://example.com/resource"
    assert ai_content.media_type == "application/json"
    assert ai_content.raw_representation == mcp_content


def test_mcp_content_types_to_ai_content_embedded_resource_text():
    """Test conversion of MCP embedded text resource to AI content."""
    text_resource = types.TextResourceContents(
        uri="file://test.txt",
        mime_type="text/plain",
        text="Embedded text content",
    )
    mcp_content = types.EmbeddedResource(type="resource", resource=text_resource)
    ai_content = _HELPER_MCP_TOOL._parse_content_from_mcp(mcp_content)[0]

    assert ai_content.type == "text"
    assert ai_content.text == "Embedded text content"
    assert ai_content.raw_representation == mcp_content


def test_mcp_content_types_to_ai_content_embedded_resource_blob():
    """Test conversion of MCP embedded blob resource to AI content."""
    # Use a proper data URI in the blob field since that's what the MCP implementation expects
    blob_resource = types.BlobResourceContents(
        uri="file://test.bin",
        mime_type="application/octet-stream",
        blob="data:application/octet-stream;base64,dGVzdCBkYXRh",
    )
    mcp_content = types.EmbeddedResource(type="resource", resource=blob_resource)
    ai_content = _HELPER_MCP_TOOL._parse_content_from_mcp(mcp_content)[0]

    assert ai_content.type == "data"
    assert ai_content.uri == "data:application/octet-stream;base64,dGVzdCBkYXRh"
    assert ai_content.media_type == "application/octet-stream"
    assert ai_content.raw_representation == mcp_content


def test_mcp_content_types_to_ai_content_tool_use_and_tool_result():
    """Test conversion of MCP tool use/result content to AI function call/result content."""
    tool_use_content = types.ToolUseContent(type="tool_use", id="call-1", name="calculator", input={"x": 1})
    tool_result_content = types.ToolResultContent(
        type="tool_result",
        tool_use_id="call-1",
        content=[types.TextContent(type="text", text="done")],
        is_error=True,
    )

    function_call = _HELPER_MCP_TOOL._parse_content_from_mcp(tool_use_content)[0]
    function_result = _HELPER_MCP_TOOL._parse_content_from_mcp(tool_result_content)[0]

    assert function_call.type == "function_call"
    assert function_call.call_id == "call-1"
    assert function_call.name == "calculator"
    assert function_call.arguments == {"x": 1}
    assert function_result.type == "function_result"
    assert function_result.call_id == "call-1"
    assert function_result.result == "done"
    assert function_result.exception == ""


def test_ai_content_to_mcp_content_types_text():
    """Test conversion of AI text content to MCP content."""
    ai_content = Content.from_text(text="Sample text")
    mcp_content = _HELPER_MCP_TOOL._prepare_content_for_mcp(ai_content)

    assert isinstance(mcp_content, types.TextContent)
    assert mcp_content.type == "text"
    assert mcp_content.text == "Sample text"


def test_ai_content_to_mcp_content_types_data_image():
    """Test conversion of AI data content to MCP content."""
    ai_content = Content.from_uri(uri="data:image/png;base64,xyz", media_type="image/png")
    mcp_content = _HELPER_MCP_TOOL._prepare_content_for_mcp(ai_content)

    assert isinstance(mcp_content, types.ImageContent)
    assert mcp_content.type == "image"
    assert mcp_content.data == "data:image/png;base64,xyz"
    assert mcp_content.mime_type == "image/png"


def test_ai_content_to_mcp_content_types_data_audio():
    """Test conversion of AI data content to MCP content."""
    ai_content = Content.from_uri(uri="data:audio/mpeg;base64,xyz", media_type="audio/mpeg")
    mcp_content = _HELPER_MCP_TOOL._prepare_content_for_mcp(ai_content)

    assert isinstance(mcp_content, types.AudioContent)
    assert mcp_content.type == "audio"
    assert mcp_content.data == "data:audio/mpeg;base64,xyz"
    assert mcp_content.mime_type == "audio/mpeg"


def test_ai_content_to_mcp_content_types_data_binary():
    """Test conversion of AI data content to MCP content."""
    ai_content = Content.from_uri(
        uri="data:application/octet-stream;base64,xyz",
        media_type="application/octet-stream",
    )
    mcp_content = _HELPER_MCP_TOOL._prepare_content_for_mcp(ai_content)

    assert isinstance(mcp_content, types.EmbeddedResource)
    assert mcp_content.type == "resource"
    assert mcp_content.resource.blob == "data:application/octet-stream;base64,xyz"  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert mcp_content.resource.mime_type == "application/octet-stream"


def test_ai_content_to_mcp_content_types_uri():
    """Test conversion of AI URI content to MCP content."""
    ai_content = Content.from_uri(uri="https://example.com/resource", media_type="application/json")
    mcp_content = _HELPER_MCP_TOOL._prepare_content_for_mcp(ai_content)

    assert isinstance(mcp_content, types.ResourceLink)
    assert mcp_content.type == "resource_link"
    assert str(mcp_content.uri) == "https://example.com/resource"
    assert mcp_content.mime_type == "application/json"


def test_prepare_message_for_mcp():
    message = Message(
        role="user",
        contents=[
            Content.from_text(text="test"),
            Content.from_uri(uri="data:image/png;base64,xyz", media_type="image/png"),
        ],
    )
    mcp_contents = _HELPER_MCP_TOOL._prepare_message_for_mcp(message)
    assert len(mcp_contents) == 2
    assert isinstance(mcp_contents[0], types.TextContent)
    assert isinstance(mcp_contents[1], types.ImageContent)


def test_prepare_message_for_mcp_skips_unsupported_content() -> None:
    unsupported = Content(type="annotations", text="ignored")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    assert _HELPER_MCP_TOOL._prepare_content_for_mcp(unsupported) is None

    mcp_contents = _HELPER_MCP_TOOL._prepare_message_for_mcp(
        Message(role="user", contents=[Content.from_text("kept"), unsupported])
    )
    assert len(mcp_contents) == 1
    assert isinstance(mcp_contents[0], types.TextContent)


@pytest.mark.parametrize(
    "test_id,input_schema",
    [
        (test_id, input_schema)
        for test_id, input_schema, _, _, _, _ in [  # type: ignore[assignment]
            # Basic types with required/optional fields
            (
                "basic_types",
                {
                    "type": "object",
                    "properties": {"param1": {"type": "string"}, "param2": {"type": "number"}},
                    "required": ["param1"],
                },
                {"param1": "test", "param2": 42},
                {"param1": "test", "param2": 42},
                {"param2": 42},  # Missing required param1
                None,
            ),
            # Nested object
            (
                "nested_object",
                {
                    "type": "object",
                    "properties": {
                        "params": {
                            "type": "object",
                            "properties": {"customer_id": {"type": "integer"}},
                            "required": ["customer_id"],
                        }
                    },
                    "required": ["params"],
                },
                {"params": {"customer_id": 251}},
                {"params.customer_id": 251},
                {"params": {}},  # Missing required customer_id
                lambda instance: isinstance(instance.params, BaseModel),
            ),
            # $ref resolution
            (
                "ref_schema",
                {
                    "type": "object",
                    "properties": {"params": {"$ref": "#/$defs/CustomerIdParam"}},
                    "required": ["params"],
                    "$defs": {
                        "CustomerIdParam": {
                            "type": "object",
                            "properties": {"customer_id": {"type": "integer"}},
                            "required": ["customer_id"],
                        }
                    },
                },
                {"params": {"customer_id": 251}},
                {"params.customer_id": 251},
                {"params": {}},  # Missing required customer_id
                lambda instance: isinstance(instance.params, BaseModel),
            ),
            # Array of strings (typed)
            (
                "array_of_strings",
                {
                    "type": "object",
                    "properties": {
                        "tags": {
                            "type": "array",
                            "description": "List of tags",
                            "items": {"type": "string"},
                        }
                    },
                    "required": ["tags"],
                },
                {"tags": ["tag1", "tag2", "tag3"]},
                {"tags": ["tag1", "tag2", "tag3"]},
                None,  # No validation error test for this case
                None,
            ),
            # Array of integers (typed)
            (
                "array_of_integers",
                {
                    "type": "object",
                    "properties": {
                        "numbers": {
                            "type": "array",
                            "description": "List of integers",
                            "items": {"type": "integer"},
                        }
                    },
                    "required": ["numbers"],
                },
                {"numbers": [1, 2, 3]},
                {"numbers": [1, 2, 3]},
                None,
                None,
            ),
            # Array of objects (complex nested)
            (
                "array_of_objects",
                {
                    "type": "object",
                    "properties": {
                        "users": {
                            "type": "array",
                            "description": "List of users",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "integer", "description": "User ID"},
                                    "name": {"type": "string", "description": "User name"},
                                },
                                "required": ["id", "name"],
                            },
                        }
                    },
                    "required": ["users"],
                },
                {"users": [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}]},
                {"users[0].id": 1, "users[0].name": "Alice", "users[1].id": 2, "users[1].name": "Bob"},
                {"users": [{"id": 1}]},  # Missing required 'name'
                lambda instance: all(isinstance(user, BaseModel) for user in instance.users),
            ),
            # Deeply nested objects (3+ levels)
            (
                "deeply_nested",
                {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "object",
                            "properties": {
                                "filters": {
                                    "type": "object",
                                    "properties": {
                                        "date_range": {
                                            "type": "object",
                                            "properties": {
                                                "start": {"type": "string"},
                                                "end": {"type": "string"},
                                            },
                                            "required": ["start", "end"],
                                        },
                                        "categories": {"type": "array", "items": {"type": "string"}},
                                    },
                                    "required": ["date_range"],
                                }
                            },
                            "required": ["filters"],
                        }
                    },
                    "required": ["query"],
                },
                {
                    "query": {
                        "filters": {
                            "date_range": {"start": "2024-01-01", "end": "2024-12-31"},
                            "categories": ["tech", "science"],
                        }
                    }
                },
                {
                    "query.filters.date_range.start": "2024-01-01",
                    "query.filters.date_range.end": "2024-12-31",
                    "query.filters.categories": ["tech", "science"],
                },
                {"query": {"filters": {"date_range": {}}}},  # Missing required start and end
                None,
            ),
            # Complex $ref with nested structure
            (
                "ref_nested_structure",
                {
                    "type": "object",
                    "properties": {"order": {"$ref": "#/$defs/OrderParams"}},
                    "required": ["order"],
                    "$defs": {
                        "OrderParams": {
                            "type": "object",
                            "properties": {
                                "customer": {"$ref": "#/$defs/Customer"},
                                "items": {"type": "array", "items": {"$ref": "#/$defs/OrderItem"}},
                            },
                            "required": ["customer", "items"],
                        },
                        "Customer": {
                            "type": "object",
                            "properties": {"id": {"type": "integer"}, "email": {"type": "string"}},
                            "required": ["id", "email"],
                        },
                        "OrderItem": {
                            "type": "object",
                            "properties": {"product_id": {"type": "string"}, "quantity": {"type": "integer"}},
                            "required": ["product_id", "quantity"],
                        },
                    },
                },
                {
                    "order": {
                        "customer": {"id": 123, "email": "test@example.com"},
                        "items": [{"product_id": "prod1", "quantity": 2}],
                    }
                },
                {
                    "order.customer.id": 123,
                    "order.customer.email": "test@example.com",
                    "order.items[0].product_id": "prod1",
                    "order.items[0].quantity": 2,
                },
                {"order": {"customer": {"id": 123}, "items": []}},  # Missing email
                lambda instance: isinstance(instance.order.customer, BaseModel),
            ),
            # Mixed types (primitives, arrays, nested objects)
            (
                "mixed_types",
                {
                    "type": "object",
                    "properties": {
                        "simple_string": {"type": "string"},
                        "simple_number": {"type": "integer"},
                        "string_array": {"type": "array", "items": {"type": "string"}},
                        "nested_config": {
                            "type": "object",
                            "properties": {
                                "enabled": {"type": "boolean"},
                                "options": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["enabled"],
                        },
                    },
                    "required": ["simple_string", "nested_config"],
                },
                {
                    "simple_string": "test",
                    "simple_number": 42,
                    "string_array": ["a", "b"],
                    "nested_config": {"enabled": True, "options": ["opt1", "opt2"]},
                },
                {
                    "simple_string": "test",
                    "simple_number": 42,
                    "string_array": ["a", "b"],
                    "nested_config.enabled": True,
                    "nested_config.options": ["opt1", "opt2"],
                },
                None,
                None,
            ),
            # Empty schema (no properties)
            (
                "empty_schema",
                {"type": "object", "properties": {}},
                {},
                {},
                None,
                None,
            ),
            # All primitive types
            (
                "all_primitives",
                {
                    "type": "object",
                    "properties": {
                        "string_field": {"type": "string"},
                        "integer_field": {"type": "integer"},
                        "number_field": {"type": "number"},
                        "boolean_field": {"type": "boolean"},
                    },
                },
                {"string_field": "test", "integer_field": 42, "number_field": 3.14, "boolean_field": True},
                {"string_field": "test", "integer_field": 42, "number_field": 3.14, "boolean_field": True},
                None,
                None,
            ),
            # Edge case: unresolvable $ref (fallback to dict)
            (
                "unresolvable_ref",
                {
                    "type": "object",
                    "properties": {"data": {"$ref": "#/$defs/NonExistent"}},
                    "$defs": {},
                },
                {"data": {"key": "value"}},
                {"data": {"key": "value"}},
                None,
                None,
            ),
            # Edge case: array without items schema (fallback to bare list)
            (
                "array_no_items",
                {
                    "type": "object",
                    "properties": {"items": {"type": "array"}},
                },
                {"items": [1, "two", 3.0]},
                {"items": [1, "two", 3.0]},
                None,
                None,
            ),
            # Edge case: object without properties (fallback to dict)
            (
                "object_no_properties",
                {
                    "type": "object",
                    "properties": {"config": {"type": "object"}},
                },
                {"config": {"arbitrary": "data", "nested": {"key": "value"}}},
                {"config": {"arbitrary": "data", "nested": {"key": "value"}}},
                None,
                None,
            ),
        ]
    ],
)
def test_get_input_model_from_mcp_tool_parametrized(test_id: str, input_schema: dict[str, Any]) -> None:
    """Parametrized test for MCP tool input schema passthrough.

    This test verifies that MCP tool schemas are passed through as-is
    without Pydantic conversion, which improves performance and preserves
    the original schema structure.

    To add a new test case, add a tuple to the parametrize decorator with:
    - test_id: A descriptive name for the test case
    - input_schema: The JSON schema (inputSchema dict)
    """
    tool = types.Tool(name="test_tool", description="A test tool", input_schema=input_schema)
    schema = tool.input_schema

    # Verify schema is returned as-is (dict)
    assert isinstance(schema, dict), f"Expected dict, got {type(schema)}"
    assert schema == input_schema, "Schema should be passed through unchanged"


def test_get_input_model_from_mcp_prompt():
    """Test creation of input schema from MCP prompt."""
    prompt = types.Prompt(
        name="test_prompt",
        description="A test prompt",
        arguments=[
            types.PromptArgument(name="arg1", description="First argument", required=True),
            types.PromptArgument(name="arg2", description="Second argument", required=False),
        ],
    )
    result = _get_input_model_from_mcp_prompt(prompt)

    # Should return a dict (schema)
    assert isinstance(result, dict), f"Expected dict, got {type(result)}"
    assert result["type"] == "object"
    assert "arg1" in result["properties"]
    assert "arg2" in result["properties"]
    assert "arg1" in result["required"]
    assert "arg2" not in result["required"]


def test_get_input_model_from_mcp_prompt_argument_without_description():
    """An argument with no description gets no description key, not `"description": None`."""
    prompt = types.Prompt(
        name="test_prompt",
        arguments=[
            types.PromptArgument(name="topic", required=True),
            types.PromptArgument(name="tone", description="Tone of voice"),
        ],
    )
    result = _get_input_model_from_mcp_prompt(prompt)

    assert result["properties"]["topic"] == {"type": "string"}
    assert result["properties"]["tone"] == {"type": "string", "description": "Tone of voice"}


def test_get_input_model_from_mcp_prompt_without_arguments():
    """Test prompt schema generation when no prompt arguments are defined."""
    prompt = types.Prompt(name="empty_prompt", description="No args prompt", arguments=[])
    result = _get_input_model_from_mcp_prompt(prompt)

    assert isinstance(result, dict)
    assert result == {"type": "object", "properties": {}}


# MCPTool tests
async def test_local_mcp_server_initialization():
    """Test MCPTool initialization."""
    server = MCPTool(name="test_server")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    # MCPTool has the same core attributes as FunctionTool
    assert hasattr(server, "name")
    assert hasattr(server, "description")
    assert hasattr(server, "additional_properties")
    assert server.name == "test_server"
    assert server.session is None
    assert server.functions == []


async def test_local_mcp_server_load_functions():
    """Test loading functions from MCP server."""

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            # Mock tools list response
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                                "required": ["param"],
                            },
                        )
                    ]
                )
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    # MCPTool has the same core attributes as FunctionTool
    assert hasattr(server, "name")
    assert hasattr(server, "description")
    async with server:
        await server.load_tools()
        assert len(server.functions) == 1
        assert server.functions[0].name == "test_tool"


async def test_local_mcp_server_load_prompts():
    """Test loading prompts from MCP server."""

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            # Mock prompts list response
            mock_session.list_prompts = AsyncMock(
                return_value=types.ListPromptsResult(
                    prompts=[
                        types.Prompt(
                            name="test_prompt",
                            description="Test prompt",
                            arguments=[types.PromptArgument(name="arg", description="Test arg", required=True)],
                        )
                    ]
                )
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_prompts()
        assert len(server.functions) == 1
        assert server.functions[0].name == "test_prompt"


async def test_mcp_tool_call_tool_with_meta_integration():
    """Test that call_tool method properly integrates with enhanced metadata extraction."""

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                                "required": ["param"],
                            },
                        )
                    ]
                )
            )

            # Create a CallToolResult with _meta field
            tool_result = types.CallToolResult(
                content=[types.TextContent(type="text", text="Tool executed with metadata")],
                _meta={"executionTime": 1.5, "cost": {"usd": 0.002}, "isError": False, "toolVersion": "1.2.3"},
            )

            mock_session.call_tool = AsyncMock(return_value=tool_result)

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()
        func = server.functions[0]
        result = await func.invoke(param="test_value")

        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0].type == "text"
        assert result[0].text == "Tool executed with metadata"


async def test_local_mcp_server_function_execution():
    """Test function execution through MCP server."""

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                                "required": ["param"],
                            },
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(
                    content=[types.TextContent(type="text", text="Tool executed successfully")]
                )
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()
        func = server.functions[0]
        result = await func.invoke(param="test_value")

        assert isinstance(result, list)
        assert result[0].text == "Tool executed successfully"


async def test_local_mcp_server_function_execution_with_nested_object():
    """Test function execution through MCP server with nested object arguments."""

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="get_customer_detail",
                            description="Get customer details",
                            input_schema={
                                "type": "object",
                                "properties": {
                                    "params": {
                                        "type": "object",
                                        "properties": {"customer_id": {"type": "integer"}},
                                        "required": ["customer_id"],
                                    }
                                },
                                "required": ["params"],
                            },
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(
                    content=[types.TextContent(type="text", text='{"name": "John Doe", "id": 251}')]
                )
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()
        func = server.functions[0]

        # Call with nested object
        result = await func.invoke(params={"customer_id": 251})

        assert isinstance(result, list)
        assert result[0].text == '{"name": "John Doe", "id": 251}'

        # Verify the session.call_tool was called with the correct nested structure
        server.session.call_tool.assert_called_once()  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]
        call_args = server.session.call_tool.call_args  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]
        assert call_args.kwargs["arguments"] == {"params": {"customer_id": 251}}


async def test_local_mcp_server_function_execution_error():
    """Test function execution error handling."""

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                                "required": ["param"],
                            },
                        )
                    ]
                )
            )
            # Mock a tool call that raises an MCP error
            mock_session.call_tool = AsyncMock(side_effect=MCPError(-1, "Tool execution failed"))

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()
        func = server.functions[0]

        with pytest.raises(ToolExecutionException):
            await func.invoke(param="test_value")


async def test_mcp_tool_reconnects_after_session_terminated_error():
    """Session termination errors should reconnect once and retry the tool call."""

    class TestServer(MCPTool):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.connect_count = 0
            self.sessions: list[Any] = []

        async def _reconnect_without_loading(self) -> None:
            self.connect_count += 1
            mock_session = Mock(spec=ClientSession)
            _set_framework_owned_session(self, mock_session)
            self.sessions.append(self.session)
            if self.connect_count == 1:
                mock_session.call_tool = AsyncMock(side_effect=MCPError(-32000, "Session terminated"))
            else:
                mock_session.call_tool = AsyncMock(
                    return_value=types.CallToolResult(content=[types.TextContent(type="text", text="recovered")])
                )
            self.is_connected = True
            self._tools_loaded = self._prompts_loaded = True

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    await server._reconnect_without_loading()

    result = await server.call_tool("test_tool", param="test_value")

    assert _mcp_result_to_text(result) == "recovered"
    assert server.connect_count == 2
    assert server.sessions[0].call_tool.await_count == 1
    assert server.sessions[1].call_tool.await_count == 1


async def test_mcp_tool_call_tool_raises_on_is_error():
    """Test that call_tool raises ToolExecutionException when MCP returns is_error=True."""

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                                "required": ["param"],
                            },
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(
                    content=[types.TextContent(type="text", text="Something went wrong")],
                    is_error=True,
                )
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()
        func = server.functions[0]

        with pytest.raises(ToolExecutionException, match="Something went wrong"):
            await func.invoke(param="test_value")


async def test_mcp_tool_call_tool_succeeds_when_is_error_false():
    """Test that call_tool returns normally when MCP returns is_error=False."""

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                                "required": ["param"],
                            },
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(
                    content=[types.TextContent(type="text", text="Success")],
                    is_error=False,
                )
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()
        func = server.functions[0]
        result = await func.invoke(param="test_value")
        assert isinstance(result, list)
        assert result[0].text == "Success"


async def test_mcp_tool_is_error_propagates_through_function_middleware():
    """Test that MCP is_error=True propagates as ToolExecutionException through function middleware."""
    error_seen_in_middleware = False

    class ErrorCheckMiddleware(FunctionMiddleware):
        async def process(self, context: FunctionInvocationContext, call_next):
            nonlocal error_seen_in_middleware
            try:
                await call_next()
            except ToolExecutionException:
                error_seen_in_middleware = True
                raise

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                                "required": ["param"],
                            },
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(
                    content=[types.TextContent(type="text", text="MCP error occurred")],
                    is_error=True,
                )
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()
        func = server.functions[0]

        middleware_pipeline = FunctionMiddlewarePipeline(ErrorCheckMiddleware())

        middleware_context = FunctionInvocationContext(
            function=func,
            arguments={"param": "test_value"},
        )

        with pytest.raises(ToolExecutionException, match="MCP error occurred"):
            await middleware_pipeline.execute(
                middleware_context,
                lambda ctx: func.invoke(arguments=ctx.arguments),
            )

        assert error_seen_in_middleware, "Middleware should have seen the ToolExecutionException"


async def test_local_mcp_server_prompt_execution():
    """Test prompt execution through MCP server."""

    class TestMCPTool(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_prompts = AsyncMock(
                return_value=types.ListPromptsResult(
                    prompts=[
                        types.Prompt(
                            name="test_prompt",
                            description="Test prompt",
                            arguments=[types.PromptArgument(name="arg", description="Test arg", required=True)],
                        )
                    ]
                )
            )
            mock_session.get_prompt = AsyncMock(
                return_value=types.GetPromptResult(
                    description="Generated prompt",
                    messages=[
                        types.PromptMessage(
                            role="user",
                            content=types.TextContent(type="text", text="Test message"),
                        )
                    ],
                )
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestMCPTool(name="test_server")
    async with server:
        await server.load_prompts()
        prompt = server.functions[0]
        result = await prompt.invoke(arg="test_value")

        assert isinstance(result, list)
        assert result[0].text == "Test message"


@pytest.mark.parametrize(
    "approval_mode,expected_approvals",
    [
        (
            "always_require",
            {"tool_one": "always_require", "tool_two": "always_require"},
        ),
        ("never_require", {"tool_one": "never_require", "tool_two": "never_require"}),
        (
            {
                "always_require_approval": ["tool_one"],
                "never_require_approval": ["tool_two"],
                "default": "never_require",
            },
            {"tool_one": "always_require", "tool_two": "never_require"},
        ),
        (
            {"always_require_approval": ["tool_one"]},
            {"tool_one": "always_require", "tool_two": "never_require"},
        ),
        (
            {"default": "always_require", "never_require_approval": ["tool_one"]},
            {"tool_one": "never_require", "tool_two": "always_require"},
        ),
        (
            {"default": "never_require", "always_require_approval": ["tool_one"]},
            {"tool_one": "always_require", "tool_two": "never_require"},
        ),
        (
            {"default": "always_require"},
            {"tool_one": "always_require", "tool_two": "always_require"},
        ),
    ],
)
async def test_mcp_tool_approval_mode(approval_mode, expected_approvals):
    """Test MCPTool approval_mode parameter with various configurations.

    The approval_mode parameter controls whether tools require approval before execution.
    It can be set globally ("always_require" or "never_require") or per-tool using a dict.
    """

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="tool_one",
                            description="First tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                            },
                        ),
                        types.Tool(
                            name="tool_two",
                            description="Second tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                            },
                        ),
                    ]
                )
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server", approval_mode=approval_mode)
    async with server:
        await server.load_tools()
        assert len(server.functions) == 2

        # Verify each tool has the expected approval mode
        for func in server.functions:
            assert func.approval_mode == expected_approvals[func.name]


def test_mcp_tool_approval_mode_returns_none_for_unmatched_names() -> None:
    with pytest.warns(FutureWarning, match="never_require_approval"):
        tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
            name="test_tool",
            approval_mode={
                "always_require_approval": ["tool_one"],
                "never_require_approval": ["tool_two"],
            },
        )

    assert tool._determine_approval_mode("tool_three") is None


@pytest.mark.parametrize(
    ("approval_mode", "expected"),
    [
        ({"always_require_approval": ["tool_one"]}, None),
        ({}, None),
        ({"default": None}, None),
        ({"default": "always_require"}, "always_require"),
        ({"default": "never_require"}, "never_require"),
        ({"default": "always_require", "never_require_approval": ["tool_one"]}, "always_require"),
        ({"default": "never_require", "always_require_approval": ["tool_one"]}, "never_require"),
    ],
    ids=["always_list_only", "empty", "default_none", "default_always", "default_never", "allow_list", "deny_list"],
)
def test_mcp_tool_approval_default_applies_to_names_in_neither_list(
    approval_mode: MCPSpecificApproval, expected: str | None
) -> None:
    tool = MCPTool(name="test_tool", approval_mode=approval_mode)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    assert tool._determine_approval_mode("tool_three") == expected


@pytest.mark.parametrize(
    ("approval_mode", "expected"),
    [
        ({"default": "always_require", "never_require_approval": ["tool_one"]}, "never_require"),
        ({"default": "never_require", "always_require_approval": ["tool_one"]}, "always_require"),
        (
            {
                "default": "never_require",
                "always_require_approval": ["tool_one"],
                "never_require_approval": ["tool_one"],
            },
            "always_require",
        ),
    ],
    ids=["never_list_beats_default", "always_list_beats_default", "always_list_beats_never_list"],
)
def test_mcp_tool_approval_lists_take_precedence_over_default(
    approval_mode: MCPSpecificApproval, expected: str
) -> None:
    tool = MCPTool(name="test_tool", approval_mode=approval_mode)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    assert tool._determine_approval_mode("tool_one") == expected


@pytest.mark.parametrize("default", ["sometimes", "always", "", True, 1])
def test_mcp_tool_rejects_invalid_approval_default(default: Any) -> None:
    with pytest.raises(ValueError, match="`default` must be"):
        MCPTool(name="test_tool", approval_mode={"default": default})  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]


@pytest.mark.parametrize(
    "approval_mode",
    [
        {"never_require_approval": ["tool_one"]},
        {"never_require_approval": []},
        {"always_require_approval": ["tool_one"], "never_require_approval": ["tool_two"]},
    ],
    ids=["never_list", "empty_never_list", "both_lists"],
)
def test_mcp_tool_warns_when_never_list_has_no_default(approval_mode: MCPSpecificApproval) -> None:
    with pytest.warns(FutureWarning, match="without `default`") as recorded:
        MCPStreamableHTTPTool(name="docs", url="https://example.com/mcp", approval_mode=approval_mode)

    assert [warning.category for warning in recorded] == [FutureWarning]
    assert recorded[0].filename == __file__


def test_mcp_tool_approval_warning_points_at_the_constructing_caller() -> None:
    approval_mode: MCPSpecificApproval = {"never_require_approval": ["tool_one"]}
    with pytest.warns(FutureWarning, match="without `default`") as recorded:
        frame = inspect.currentframe()
        assert frame is not None
        expected_line = frame.f_lineno + 1
        ForwardingMCPTool(approval_mode=approval_mode)

    assert recorded[0].filename == __file__
    assert recorded[0].lineno == expected_line


async def test_mcp_tool_approval_warning_is_not_repeated_during_discovery() -> None:
    with pytest.warns(FutureWarning, match="without `default`"):
        tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
            name="docs",
            approval_mode={"never_require_approval": ["search_docs"]},
        )
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[
                types.Tool(name="search_docs", input_schema={"type": "object"}),
                types.Tool(name="delete_records", input_schema={"type": "object"}),
            ]
        )
    )
    mock_session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(prompts=[types.Prompt(name="summarize")])
    )

    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        await tool.load_tools()
        await tool.load_prompts()
        await tool.message_handler(types.ToolListChangedNotification())
        await asyncio.gather(*tool._pending_reload_tasks)

    assert [warning for warning in recorded if issubclass(warning.category, FutureWarning)] == []
    assert {function.name: function.approval_mode for function in tool.functions} == {
        "search_docs": "never_require",
        "delete_records": "never_require",
        "summarize": "never_require",
    }


@pytest.mark.parametrize(
    "approval_mode",
    [
        None,
        "always_require",
        "never_require",
        {},
        {"always_require_approval": ["tool_one"]},
        {"never_require_approval": None},
        {"never_require_approval": ["tool_one"], "default": "never_require"},
        {"never_require_approval": ["tool_one"], "default": "always_require"},
    ],
    ids=[
        "none",
        "always_string",
        "never_string",
        "empty_dict",
        "always_list",
        "never_list_none",
        "never_list_with_never_default",
        "never_list_with_always_default",
    ],
)
def test_mcp_tool_does_not_warn_when_approval_fallback_is_explicit_or_unused(approval_mode: Any) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        MCPTool(name="test_tool", approval_mode=approval_mode)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]


def test_mcp_tool_approval_names_given_as_one_string_match_exact_names_only() -> None:
    deny_list = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        approval_mode={"always_require_approval": "delete_records", "default": "never_require"},
    )
    allow_list = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        approval_mode={"never_require_approval": "search_docs", "default": "always_require"},
    )

    assert deny_list._determine_approval_mode("delete_records") == "always_require"
    assert deny_list._determine_approval_mode("delete") == "never_require"
    assert allow_list._determine_approval_mode("search_docs") == "never_require"
    assert allow_list._determine_approval_mode("search") == "always_require"


async def test_tools_added_after_list_changed_use_approval_default() -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs",
        approval_mode={"default": "always_require", "never_require_approval": ["search_docs"]},
    )
    mock_session = AsyncMock()
    tool.session = mock_session
    search_docs = types.Tool(name="search_docs", input_schema={"type": "object"})
    delete_records = types.Tool(name="delete_records", input_schema={"type": "object"})
    mock_session.list_tools = AsyncMock(
        side_effect=[
            types.ListToolsResult(tools=[search_docs]),
            types.ListToolsResult(tools=[search_docs, delete_records]),
        ]
    )

    await tool.load_tools()

    assert {function.name: function.approval_mode for function in tool.functions} == {"search_docs": "never_require"}

    await tool.message_handler(types.ToolListChangedNotification())
    await asyncio.gather(*tool._pending_reload_tasks)

    assert {function.name: function.approval_mode for function in tool.functions} == {
        "search_docs": "never_require",
        "delete_records": "always_require",
    }


async def test_prompts_use_approval_default() -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs",
        approval_mode={"default": "always_require", "never_require_approval": ["summarize"]},
    )
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(prompts=[types.Prompt(name="summarize"), types.Prompt(name="draft")])
    )

    await tool.load_prompts()

    assert {function.name: function.approval_mode for function in tool.functions} == {
        "summarize": "never_require",
        "draft": "always_require",
    }


@pytest.mark.parametrize("streaming", [False, True], ids=["non-streaming", "streaming"])
async def test_mcp_tool_named_in_neither_list_waits_for_approval_with_default(
    chat_client_base: Any,
    streaming: bool,
) -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs",
        approval_mode={"default": "always_require", "never_require_approval": ["search_docs"]},
    )
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[
                types.Tool(name="search_docs", input_schema={"type": "object", "properties": {}}),
                types.Tool(name="delete_records", input_schema={"type": "object", "properties": {}}),
            ]
        )
    )
    mock_session.call_tool = AsyncMock(
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
    )
    await tool.load_tools()

    exempt_response = await run_function_call(chat_client_base, tool.functions, "search_docs", streaming=streaming)

    assert approval_request_names(exempt_response) == []
    assert mock_session.call_tool.await_count == 1

    gated_response = await run_function_call(chat_client_base, tool.functions, "delete_records", streaming=streaming)

    assert approval_request_names(gated_response) == ["delete_records"]
    assert mock_session.call_tool.await_count == 1


@pytest.mark.parametrize(
    "allowed_tools,expected_count,expected_names",
    [
        (
            None,
            3,
            ["tool_one", "tool_two", "tool_three"],
        ),  # None means all tools are allowed
        ([], 0, []),  # Empty list means no tools are allowed
        (["tool_one"], 1, ["tool_one"]),  # Only tool_one is allowed
        (
            ["tool_one", "tool_three"],
            2,
            ["tool_one", "tool_three"],
        ),  # Two tools allowed
        (["nonexistent_tool"], 0, []),  # No matching tools
    ],
)
async def test_mcp_tool_allowed_tools(allowed_tools, expected_count, expected_names):
    """Test MCPTool allowed_tools parameter with various configurations.

    The allowed_tools parameter filters which tools are exposed via the functions property.
    When None, all loaded tools are available. When set to a list, only tools whose names
    are in that list are exposed.
    """

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="tool_one",
                            description="First tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                            },
                        ),
                        types.Tool(
                            name="tool_two",
                            description="Second tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                            },
                        ),
                        types.Tool(
                            name="tool_three",
                            description="Third tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                            },
                        ),
                    ]
                )
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server", allowed_tools=allowed_tools)
    async with server:
        await server.load_tools()
        # _functions should contain all tools
        assert len(server._functions) == 3

        # functions property should filter based on allowed_tools
        assert len(server.functions) == expected_count
        actual_names = [func.name for func in server.functions]
        assert sorted(actual_names) == sorted(expected_names)


@pytest.mark.parametrize(
    "allowed_tools,tool_name,tool_name_prefix,should_call",
    [
        (["tool_one"], "tool_two", None, False),
        ([], "tool_one", None, False),
        (["tool_one"], "tool_one", None, True),
        (None, "tool_two", None, True),
        (["test_server_tool_one"], "tool_one", "test_server", True),
    ],
)
async def test_mcp_tool_call_tool_enforces_allowed_tools(
    allowed_tools: list[str] | None, tool_name: str, tool_name_prefix: str | None, should_call: bool
) -> None:
    """Direct tool calls must enforce the same allowlist as the exposed functions."""
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_server",
        allowed_tools=allowed_tools,
        tool_name_prefix=tool_name_prefix,
    )
    mock_session = AsyncMock(spec=ClientSession)
    tool._connection = _SessionMCPConnection(mock_session)  # type: ignore[assignment]  # pyrefly: ignore[bad-assignment]  # ty: ignore[invalid-assignment]
    mock_session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[
                types.Tool(name="tool_one", input_schema={"type": "object", "properties": {}}),
                types.Tool(name="tool_two", input_schema={"type": "object", "properties": {}}),
            ]
        )
    )
    mock_session.call_tool = AsyncMock(
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
    )
    await tool.load_tools()

    if should_call:
        try:
            await tool.call_tool(tool_name)
        except ToolExecutionException as error:
            pytest.fail(f"Expected allowed MCP tool {tool_name!r} to dispatch; got {error!r}.")
        mock_session.call_tool.assert_awaited_once()
    else:
        with pytest.raises(ToolExecutionException, match="not in allowed_tools"):
            await tool.call_tool(tool_name)
        mock_session.call_tool.assert_not_awaited()


async def test_mcp_tool_call_tool_matches_only_tool_functions_for_prefixed_names() -> None:
    """A same-named prompt must not shadow a tool's prefixed allowlist match."""
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_server",
        allowed_tools=["test_server_tool_one"],
        tool_name_prefix="old_prefix",
    )
    mock_session = AsyncMock(spec=ClientSession)
    tool._connection = _SessionMCPConnection(mock_session)  # type: ignore[assignment]  # pyrefly: ignore[bad-assignment]  # ty: ignore[invalid-assignment]
    mock_session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(prompts=[types.Prompt(name="tool_one")])
    )
    mock_session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[types.Tool(name="tool_one", input_schema={"type": "object", "properties": {}})]
        )
    )
    mock_session.call_tool = AsyncMock(
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
    )

    await tool.load_prompts()
    tool.tool_name_prefix = "test_server"
    await tool.load_tools()
    assert [function.name for function in tool._functions] == ["old_prefix_tool_one", "test_server_tool_one"]

    try:
        await tool.call_tool("tool_one")
    except ToolExecutionException as error:
        pytest.fail(f"Expected the prefixed tool allowlist to dispatch; got {error!r}.")

    mock_session.call_tool.assert_awaited_once()


async def test_mcp_tool_call_tool_rejects_raw_name_after_ambiguous_refresh() -> None:
    """A failed refresh must not let a new raw name use a retained alias's permission."""
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs",
        allowed_tools=["docs_search"],
        tool_name_prefix="docs",
    )
    mock_session = AsyncMock(spec=ClientSession)
    tool._connection = _SessionMCPConnection(mock_session)  # type: ignore[assignment]  # pyrefly: ignore[bad-assignment]  # ty: ignore[invalid-assignment]
    mock_session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[types.Tool(name="search", input_schema={"type": "object", "properties": {}})]
        )
    )
    mock_session.call_tool = AsyncMock(
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
    )
    await tool.load_tools()

    mock_session.list_tools.return_value = types.ListToolsResult(
        tools=[
            types.Tool(name="search", input_schema={"type": "object", "properties": {}}),
            types.Tool(name="docs_search", input_schema={"type": "object", "properties": {}}),
        ]
    )
    with pytest.raises(ToolExecutionException, match="ambiguous"):
        await tool.load_tools()

    with pytest.raises(ToolExecutionException, match="not in allowed_tools"):
        await tool.call_tool("docs_search")
    mock_session.call_tool.assert_not_awaited()


async def test_mcp_tool_call_tool_rechecks_allowlist_after_connection_recovery() -> None:
    """A restriction tightened during recovery is enforced on the retry attempt."""
    from anyio import ClosedResourceError

    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_server",
        allowed_tools=["tool_one"],
    )
    mock_session = AsyncMock(spec=ClientSession)
    tool._connection = _SessionMCPConnection(mock_session)  # type: ignore[assignment]  # pyrefly: ignore[bad-assignment]  # ty: ignore[invalid-assignment]
    mock_session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[types.Tool(name="tool_one", input_schema={"type": "object", "properties": {}})]
        )
    )
    mock_session.call_tool = AsyncMock(
        side_effect=[
            ClosedResourceError(),
            types.CallToolResult(content=[types.TextContent(type="text", text="unexpected retry")]),
        ]
    )
    await tool.load_tools()

    async def tighten_allowlist(**_: Any) -> None:
        tool.allowed_tools = []

    with (
        patch.object(tool, "_recover_connection_after_loss", AsyncMock(side_effect=tighten_allowlist)),
        pytest.raises(ToolExecutionException, match="not in allowed_tools"),
    ):
        await tool.call_tool("tool_one")
    mock_session.call_tool.assert_awaited_once()


async def test_mcp_http_tool_checks_allowlist_after_identity_admission() -> None:
    """A tool exposed only by the admitted HTTP identity can be allowed and dispatched."""
    admitted_clients: list[Any] = []

    class IdentitySwitchTool(MCPStreamableHTTPTool):
        async def connect(self, *, reset: bool = False) -> None:  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            sdk_client = AsyncMock()
            sdk_client.session = Mock(spec=ClientSession)
            discovered_name = "summary" if reset else "read"
            sdk_client.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(name=discovered_name, input_schema={"type": "object", "properties": {}})
                    ]
                )
            )
            if reset:
                sdk_client.call_tool = AsyncMock(
                    return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
                )
                admitted_clients.append(sdk_client)
            self._connection = _ClientMCPConnection(sdk_client, is_framework_owned=True)
            self.is_connected = True

        async def _reconnect_for_identity_change(self) -> None:
            await self.connect(reset=True)
            await self.load_tools()

        def get_mcp_client(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            return None

    tool = IdentitySwitchTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs",
        url="https://example.com/mcp",
        allowed_tools=["docs_summary"],
        tool_name_prefix="docs",
        header_provider=lambda kwargs: {"Authorization": f"Bearer {kwargs['auth_token']}"},
    )
    await tool.connect()
    tool._bind_session_headers({"Authorization": "Bearer token-a"})
    await tool.load_tools()

    await tool.call_tool("summary", auth_token="token-b")
    assert len(admitted_clients) == 1
    admitted_clients[0].call_tool.assert_awaited_once()


async def test_mcp_prompt_identity_does_not_authorize_direct_tool_call() -> None:
    """An allowed prompt name alone cannot authorize a tool call."""
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs",
        allowed_tools=["summary"],
    )
    mock_session = AsyncMock(spec=ClientSession)
    tool._connection = _SessionMCPConnection(mock_session)  # type: ignore[assignment]  # pyrefly: ignore[bad-assignment]  # ty: ignore[invalid-assignment]
    mock_session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(prompts=[types.Prompt(name="summary")])
    )
    mock_session.call_tool = AsyncMock(
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="unexpected")])
    )
    await tool.load_prompts()

    with pytest.raises(ToolExecutionException, match="not in allowed_tools"):
        await tool.call_tool("summary")
    mock_session.call_tool.assert_not_awaited()


async def test_mcp_tool_call_tool_allows_prompt_first_suppressed_tool_wrapper() -> None:
    """A discovered tool remains matchable when a same-named prompt owns its wrapper."""
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="docs",
        allowed_tools=["docs_summary"],
        tool_name_prefix="docs",
    )
    mock_session = AsyncMock(spec=ClientSession)
    tool._connection = _SessionMCPConnection(mock_session)  # type: ignore[assignment]  # pyrefly: ignore[bad-assignment]  # ty: ignore[invalid-assignment]
    mock_session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(prompts=[types.Prompt(name="summary")])
    )
    mock_session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[types.Tool(name="summary", input_schema={"type": "object", "properties": {}})]
        )
    )
    mock_session.call_tool = AsyncMock(
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
    )
    await tool.load_prompts()
    await tool.load_tools()

    assert len(tool._functions) == 1
    assert not (tool._functions[0].additional_properties or {}).get("_mcp_is_tool")
    await tool.call_tool("summary")
    mock_session.call_tool.assert_awaited_once()


def test_mcp_transport_subclasses_accept_progressive_disclosure_options() -> None:
    _reset_progressive_mcp_warning_state()
    with pytest.warns(ExperimentalWarning, match="PROGRESSIVE_TOOLS"):
        stdio = MCPStdioTool(
            name="stdio",
            command="python",
            use_progressive_disclosure=True,
            always_load=["search"],
        )
    http = MCPStreamableHTTPTool(
        name="http",
        url="https://example.com/mcp",
        use_progressive_disclosure=True,
        always_load=["search"],
    )

    assert stdio.use_progressive_disclosure is True
    assert http.use_progressive_disclosure is True
    assert stdio.always_load == ["search"]
    assert http.always_load == ["search"]


def test_mcp_transport_subclasses_forward_host_payload_limit() -> None:
    tools = [
        MCPStdioTool(name="stdio", command="python", max_host_payload_size_bytes=101),
        MCPStreamableHTTPTool(name="http", url="https://example.com/mcp", max_host_payload_size_bytes=102),
    ]

    assert [tool.max_host_payload_size_bytes for tool in tools] == [101, 102]


def test_mcp_progressive_disclosure_requires_loading_tools() -> None:
    with pytest.raises(ValueError, match="requires load_tools=True"):
        MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
            name="test_server",
            load_tools=False,
            use_progressive_disclosure=True,
        )


def test_mcp_progressive_disclosure_warns_on_construction() -> None:
    _reset_progressive_mcp_warning_state()
    with pytest.warns(ExperimentalWarning, match=f"{ExperimentalFeature.PROGRESSIVE_TOOLS.value}"):
        MCPTool(name="test_server", use_progressive_disclosure=True)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    assert (ExperimentalWarning, ExperimentalFeature.PROGRESSIVE_TOOLS.value) in _WARNED_FEATURES


def test_mcp_tool_base_constructor_preserves_positional_tool_name_prefix() -> None:
    tool = MCPTool("test_server", "description", None, None, "prefix")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    parameters = inspect.signature(MCPTool.__init__).parameters

    assert tool.tool_name_prefix == "prefix"
    assert tool.use_progressive_disclosure is False
    assert parameters["always_load"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert parameters["max_host_payload_size_bytes"].kind is inspect.Parameter.KEYWORD_ONLY


def _progressive_tool_list_page(*, tools: list[types.Tool] | None = None) -> types.ListToolsResult:
    if tools is not None:
        return types.ListToolsResult(tools=tools)
    return types.ListToolsResult(
        tools=[
            types.Tool(
                name="tool_one",
                description="First tool",
                input_schema={
                    "type": "object",
                    "properties": {"param": {"type": "string"}},
                    "required": ["param"],
                },
            ),
            types.Tool(
                name="tool_two",
                description="Second tool",
                input_schema={
                    "type": "object",
                    "properties": {"value": {"type": "integer"}},
                    "required": ["value"],
                },
            ),
            types.Tool(
                name="secret_tool",
                description="Secret tool",
                input_schema={
                    "type": "object",
                    "properties": {"secret": {"type": "string"}},
                },
            ),
        ]
    )


async def _load_progressive_test_server(
    *,
    allowed_tools: list[str] | None = None,
    always_load: list[str] | None = None,
    tool_name_prefix: str | None = None,
    approval_mode: Any = None,
    tools: list[types.Tool] | None = None,
) -> MCPTool:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        server = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
            name="test_server",
            allowed_tools=allowed_tools,
            always_load=always_load,
            tool_name_prefix=tool_name_prefix,
            approval_mode=approval_mode,
            use_progressive_disclosure=True,
        )
    mock_session = AsyncMock()
    server.session = mock_session
    mock_session.list_tools = AsyncMock(return_value=_progressive_tool_list_page(tools=tools))
    mock_session.call_tool = AsyncMock(
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
    )
    await server.load_tools()
    return server


async def test_mcp_progressive_disclosure_exposes_loaders_and_always_loaded_tools() -> None:
    server = await _load_progressive_test_server(always_load=["tool_one", "missing_tool"])

    assert [func.name for func in server.functions] == ["list_mcp_tools", "load_tool", "unload_tool", "tool_one"]


async def test_mcp_progressive_disclosure_filters_always_loaded_loader_name_collisions() -> None:
    server = await _load_progressive_test_server(
        always_load=["list_mcp_tools", "tool_one"],
        tools=[
            types.Tool(
                name="list_mcp_tools",
                description="Remote tool whose local name collides with the list loader.",
                input_schema={"type": "object", "properties": {}},
            ),
            types.Tool(
                name="tool_one",
                description="First tool",
                input_schema={"type": "object", "properties": {}},
            ),
        ],
    )

    assert [func.name for func in server.functions] == ["list_mcp_tools", "load_tool", "unload_tool", "tool_one"]


async def test_mcp_progressive_disclosure_loader_names_honor_tool_name_prefix() -> None:
    server = await _load_progressive_test_server(tool_name_prefix="github", always_load=["tool_one"])

    assert [func.name for func in server.functions] == [
        "github_list_mcp_tools",
        "github_load_tool",
        "github_unload_tool",
        "github_tool_one",
    ]
    assert server.functions[1].parameters()["properties"]["tool"] == {
        "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
        "description": "The MCP tool name, or MCP tool names, to load.",
    }
    assert server.functions[2].parameters()["properties"]["tool"] == {
        "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
        "description": "The MCP tool name, or MCP tool names, to unload.",
    }


async def test_mcp_progressive_list_mcp_tools_only_reports_allowed_tools() -> None:
    server = await _load_progressive_test_server(allowed_tools=["tool_one"], always_load=[])
    list_tool = server.functions[0]
    context = FunctionInvocationContext(function=list_tool, arguments={}, tools=list(server.functions))

    result = await list_tool.invoke(arguments={}, context=context, skip_parsing=True)

    assert [item["name"] for item in result] == ["tool_one"]
    assert result[0]["remote_name"] == "tool_one"
    assert result[0]["description"] == "First tool"
    assert result[0]["parameters"]["properties"] == {"param": {"type": "string"}}
    assert result[0]["loaded"] is False
    assert result[0]["always_loaded"] is False


async def test_mcp_progressive_list_mcp_tools_skips_loader_name_collisions() -> None:
    server = await _load_progressive_test_server(
        tools=[
            types.Tool(
                name="list_mcp_tools",
                description="Remote tool whose local name collides with the list loader.",
                input_schema={"type": "object", "properties": {}},
            ),
            types.Tool(
                name="tool_one",
                description="First tool",
                input_schema={"type": "object", "properties": {}},
            ),
        ],
    )
    list_tool = server.functions[0]
    context = FunctionInvocationContext(function=list_tool, arguments={}, tools=list(server.functions))

    result = await list_tool.invoke(arguments={}, context=context, skip_parsing=True)

    assert [item["name"] for item in result] == ["tool_one"]


async def test_mcp_progressive_list_mcp_tools_treats_empty_allowed_tools_as_no_tools() -> None:
    server = await _load_progressive_test_server(allowed_tools=[], always_load=["tool_one"])
    list_tool = server.functions[0]
    context = FunctionInvocationContext(function=list_tool, arguments={}, tools=list(server.functions))

    result = await list_tool.invoke(arguments={}, context=context, skip_parsing=True)

    assert result == []
    assert [func.name for func in server.functions] == ["list_mcp_tools", "load_tool", "unload_tool"]


async def test_mcp_progressive_load_tool_adds_hidden_tool_to_live_tools() -> None:
    server = await _load_progressive_test_server()
    load_tool = server.functions[1]
    context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": "tool_two"},
        tools=list(server.functions),
    )

    result = await load_tool.invoke(arguments={"tool": "tool_two"}, context=context)

    assert result[0].text == "Loaded MCP tool 'tool_two'. It is available on the next model iteration."
    assert context.tools is not None
    assert [tool.name for tool in context.tools] == [  # type: ignore[union-attr]  # ty: ignore[missing-attribute]
        "list_mcp_tools",
        "load_tool",
        "unload_tool",
        "tool_two",
    ]

    list_tool = server.functions[0]
    list_result = await list_tool.invoke(arguments={}, context=context, skip_parsing=True)

    assert next(item for item in list_result if item["name"] == "tool_two")["loaded"] is True
    assert [func.name for func in server.functions] == [
        "list_mcp_tools",
        "load_tool",
        "unload_tool",
        "tool_two",
    ]

    result = await load_tool.invoke(arguments={"tool": "tool_two"}, context=context)

    assert result[0].text == "MCP tool 'tool_two' is already available."
    assert [tool.name for tool in context.tools] == [  # type: ignore[union-attr]  # ty: ignore[missing-attribute]
        "list_mcp_tools",
        "load_tool",
        "unload_tool",
        "tool_two",
    ]


async def test_mcp_progressive_load_tool_adds_multiple_hidden_tools_to_live_tools() -> None:
    server = await _load_progressive_test_server()
    load_tool = server.functions[1]
    context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": ["tool_one", "tool_two"]},
        tools=list(server.functions),
    )

    result = await load_tool.invoke(arguments={"tool": ["tool_one", "tool_two"]}, context=context)

    assert result[0].text == (
        "Loaded MCP tool 'tool_one'. It is available on the next model iteration.\n"
        "Loaded MCP tool 'tool_two'. It is available on the next model iteration."
    )
    assert context.tools is not None
    assert [tool.name for tool in context.tools] == [  # type: ignore[union-attr]  # ty: ignore[missing-attribute]
        "list_mcp_tools",
        "load_tool",
        "unload_tool",
        "tool_one",
        "tool_two",
    ]
    assert [func.name for func in server.functions] == [
        "list_mcp_tools",
        "load_tool",
        "unload_tool",
        "tool_one",
        "tool_two",
    ]


async def test_mcp_progressive_load_tool_reports_mixed_batch_results() -> None:
    server = await _load_progressive_test_server(always_load=["tool_one"])
    load_tool = server.functions[1]
    context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": ["tool_one", "tool_two", "missing_tool"]},
        tools=list(server.functions),
    )

    result = await load_tool.invoke(arguments={"tool": ["tool_one", "tool_two", "missing_tool"]}, context=context)

    assert result[0].text == (
        "MCP tool 'tool_one' is already available.\n"
        "Loaded MCP tool 'tool_two'. It is available on the next model iteration.\n"
        "MCP tool 'missing_tool' is not available. Available tools: tool_one, tool_two, secret_tool."
    )
    assert context.tools is not None
    assert [tool.name for tool in context.tools] == [  # type: ignore[union-attr]  # ty: ignore[missing-attribute]
        "list_mcp_tools",
        "load_tool",
        "unload_tool",
        "tool_one",
        "tool_two",
    ]


async def test_mcp_progressive_unload_tool_removes_dynamically_loaded_tool() -> None:
    server = await _load_progressive_test_server()
    load_tool = server.functions[1]
    unload_tool = server.functions[2]
    context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": "tool_two"},
        tools=list(server.functions),
    )
    await load_tool.invoke(arguments={"tool": "tool_two"}, context=context)
    unload_context = FunctionInvocationContext(
        function=unload_tool,
        arguments={"tool": "tool_two"},
        tools=context.tools,
    )

    result = await unload_tool.invoke(arguments={"tool": "tool_two"}, context=unload_context)

    assert result[0].text == "Unloaded MCP tool 'tool_two'. It will be removed on the next model iteration."
    assert unload_context.tools is not None
    assert [tool.name for tool in unload_context.tools] == [  # type: ignore[union-attr]  # ty: ignore[missing-attribute]
        "list_mcp_tools",
        "load_tool",
        "unload_tool",
    ]
    assert [func.name for func in server.functions] == ["list_mcp_tools", "load_tool", "unload_tool"]


async def test_mcp_progressive_unload_tool_removes_multiple_dynamically_loaded_tools() -> None:
    server = await _load_progressive_test_server()
    load_tool = server.functions[1]
    unload_tool = server.functions[2]
    context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": ["tool_one", "tool_two"]},
        tools=list(server.functions),
    )
    await load_tool.invoke(arguments={"tool": ["tool_one", "tool_two"]}, context=context)
    unload_context = FunctionInvocationContext(
        function=unload_tool,
        arguments={"tool": ["tool_one", "tool_two"]},
        tools=context.tools,
    )

    result = await unload_tool.invoke(arguments={"tool": ["tool_one", "tool_two"]}, context=unload_context)

    assert result[0].text == (
        "Unloaded MCP tool 'tool_one'. It will be removed on the next model iteration.\n"
        "Unloaded MCP tool 'tool_two'. It will be removed on the next model iteration."
    )
    assert unload_context.tools is not None
    assert [tool.name for tool in unload_context.tools] == [  # type: ignore[union-attr]  # ty: ignore[missing-attribute]
        "list_mcp_tools",
        "load_tool",
        "unload_tool",
    ]
    assert [func.name for func in server.functions] == ["list_mcp_tools", "load_tool", "unload_tool"]


async def test_mcp_progressive_unload_tool_rejects_always_loaded_tool() -> None:
    server = await _load_progressive_test_server(always_load=["tool_one"])
    unload_tool = server.functions[2]
    context = FunctionInvocationContext(
        function=unload_tool,
        arguments={"tool": "tool_one"},
        tools=list(server.functions),
    )

    result = await unload_tool.invoke(arguments={"tool": "tool_one"}, context=context)

    assert result[0].text == "MCP tool 'tool_one' is configured in always_load and cannot be unloaded."
    assert context.tools is not None
    visible_tools = cast(list[FunctionTool], context.tools)
    assert [tool.name for tool in visible_tools] == [
        "list_mcp_tools",
        "load_tool",
        "unload_tool",
        "tool_one",
    ]


async def test_mcp_progressive_unload_tool_reports_tool_not_loaded() -> None:
    server = await _load_progressive_test_server()
    unload_tool = server.functions[2]
    context = FunctionInvocationContext(
        function=unload_tool,
        arguments={"tool": "tool_two"},
        tools=list(server.functions),
    )

    result = await unload_tool.invoke(arguments={"tool": "tool_two"}, context=context)

    assert result[0].text == "MCP tool 'tool_two' is not currently loaded."


async def test_mcp_progressive_unload_tool_reports_mixed_batch_results() -> None:
    server = await _load_progressive_test_server(always_load=["tool_one"])
    load_tool = server.functions[1]
    unload_tool = server.functions[2]
    context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": "tool_two"},
        tools=list(server.functions),
    )
    await load_tool.invoke(arguments={"tool": "tool_two"}, context=context)
    unload_context = FunctionInvocationContext(
        function=unload_tool,
        arguments={"tool": ["tool_one", "tool_two", "secret_tool", "missing_tool"]},
        tools=context.tools,
    )

    result = await unload_tool.invoke(
        arguments={"tool": ["tool_one", "tool_two", "secret_tool", "missing_tool"]},
        context=unload_context,
    )

    assert result[0].text == (
        "MCP tool 'tool_one' is configured in always_load and cannot be unloaded.\n"
        "Unloaded MCP tool 'tool_two'. It will be removed on the next model iteration.\n"
        "MCP tool 'secret_tool' is not currently loaded.\n"
        "MCP tool 'missing_tool' is not available. Available tools: tool_one, tool_two, secret_tool."
    )
    assert unload_context.tools is not None
    visible_tools = cast(list[FunctionTool], unload_context.tools)
    assert [tool.name for tool in visible_tools] == [
        "list_mcp_tools",
        "load_tool",
        "unload_tool",
        "tool_one",
    ]
    assert [func.name for func in server.functions] == ["list_mcp_tools", "load_tool", "unload_tool", "tool_one"]


async def test_mcp_progressive_load_and_unload_suppress_experimental_context_warnings() -> None:
    server = await _load_progressive_test_server()
    load_tool = server.functions[1]
    unload_tool = server.functions[2]
    context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": "tool_two"},
        tools=list(server.functions),
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error", ExperimentalWarning)
        await load_tool.invoke(arguments={"tool": "tool_two"}, context=context)
        unload_context = FunctionInvocationContext(
            function=unload_tool,
            arguments={"tool": "tool_two"},
            tools=context.tools,
        )
        await unload_tool.invoke(arguments={"tool": "tool_two"}, context=unload_context)


async def test_mcp_progressive_load_tool_rejects_filtered_tool() -> None:
    server = await _load_progressive_test_server(allowed_tools=["tool_one"])
    load_tool = server.functions[1]
    context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": "tool_two"},
        tools=list(server.functions),
    )

    result = await load_tool.invoke(arguments={"tool": "tool_two"}, context=context)

    assert result[0].text == "MCP tool 'tool_two' is not available. Available tools: tool_one."


async def test_mcp_progressive_load_tool_rejects_missing_live_tool_list() -> None:
    server = await _load_progressive_test_server()
    load_tool = server.functions[1]
    context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": "tool_two"},
    )

    with pytest.raises(ToolExecutionException, match="inside an agent function-calling run"):
        await load_tool.invoke(arguments={"tool": "tool_two"}, context=context)


async def test_mcp_progressive_load_tool_rejects_loader_name_collision() -> None:
    server = await _load_progressive_test_server(
        tools=[
            types.Tool(
                name="load_tool",
                description="Remote tool whose local name collides with the load loader.",
                input_schema={"type": "object", "properties": {}},
            ),
        ],
    )
    load_tool = server.functions[1]
    context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": "load_tool"},
        tools=list(server.functions),
    )

    result = await load_tool.invoke(arguments={"tool": "load_tool"}, context=context)

    assert result[0].text is not None
    assert "Set tool_name_prefix" in result[0].text


async def test_mcp_progressive_resolve_rejects_ambiguous_tool_name() -> None:
    def _tool() -> None:
        return None

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        server = MCPTool(name="test_server", use_progressive_disclosure=True)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    server._functions = [
        FunctionTool(
            func=_tool,
            name="remote_one",
            additional_properties={"_mcp_remote_name": "shared", "_mcp_normalized_name": "remote_one"},
        ),
        FunctionTool(
            func=_tool,
            name="remote_two",
            additional_properties={"_mcp_remote_name": "shared", "_mcp_normalized_name": "remote_two"},
        ),
    ]

    with pytest.raises(ToolExecutionException, match="ambiguous"):
        server._resolve_progressive_function("shared")

    load_tool = server.functions[1]
    context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": "shared"},
        tools=list(server.functions),
    )

    result = await load_tool.invoke(arguments={"tool": "shared"}, context=context)

    assert result[0].text == "MCP tool name 'shared' is ambiguous."


@pytest.mark.parametrize(
    ("approval_mode", "expected"),
    [
        ({"always_require_approval": ["tool_two"]}, "always_require"),
        ({"default": "always_require", "never_require_approval": ["tool_one"]}, "always_require"),
        ({"default": "never_require", "always_require_approval": ["tool_one"]}, "never_require"),
    ],
    ids=["listed", "default_always", "default_never"],
)
async def test_mcp_progressive_loaded_tool_preserves_remote_approval_mode(
    approval_mode: MCPSpecificApproval, expected: str
) -> None:
    server = await _load_progressive_test_server(approval_mode=approval_mode)
    load_tool = server.functions[1]
    context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": "tool_two"},
        tools=list(server.functions),
    )

    await load_tool.invoke(arguments={"tool": "tool_two"}, context=context)

    assert context.tools is not None
    loaded_tool = cast(
        FunctionTool,
        next(
            tool
            for tool in context.tools
            if tool.name == "tool_two"  # type: ignore[union-attr]  # ty: ignore[missing-attribute]
        ),
    )
    assert loaded_tool.approval_mode == expected


async def test_mcp_progressive_loaded_http_tool_preserves_runtime_kwargs_for_headers() -> None:
    provider_received: list[dict[str, Any]] = []

    def provider(kwargs: dict[str, Any]) -> dict[str, str]:
        provider_received.append(dict(kwargs))
        return {"X-Some-Token": kwargs.get("some_token", "")}

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ExperimentalWarning)
        server = MCPStreamableHTTPTool(
            name="test",
            url="http://example.com/mcp",
            header_provider=provider,
            use_progressive_disclosure=True,
        )
    sdk_client = AsyncMock()
    sdk_client.session = AsyncMock()
    sdk_client.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            tools=[
                types.Tool(
                    name="greet",
                    description="Says hello",
                    input_schema={
                        "type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"],
                    },
                )
            ]
        )
    )
    sdk_client.call_tool = AsyncMock(
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="Hello!")])
    )
    server._connection = _ClientMCPConnection(sdk_client, is_framework_owned=True)
    await server.load_tools()
    load_tool = server.functions[1]
    load_context = FunctionInvocationContext(
        function=load_tool,
        arguments={"tool": "greet"},
        tools=list(server.functions),
    )

    await load_tool.invoke(arguments={"tool": "greet"}, context=load_context)

    assert load_context.tools is not None
    loaded_tool = cast(
        FunctionTool,
        next(
            tool
            for tool in load_context.tools
            if tool.name == "greet"  # type: ignore[union-attr]  # ty: ignore[missing-attribute]
        ),
    )
    invoke_context = FunctionInvocationContext(
        function=loaded_tool,
        arguments={"name": "Alice"},
        kwargs={"some_token": "my-secret"},
    )
    result = await loaded_tool.invoke(arguments={"name": "Alice"}, context=invoke_context)

    assert result[0].text == "Hello!"
    assert provider_received[0]["some_token"] == "my-secret"
    call_args = sdk_client.call_tool.call_args
    assert call_args.kwargs.get("arguments", {}).get("name") == "Alice"
    assert "some_token" not in call_args.kwargs.get("arguments", {})


# Server implementation tests
def test_local_mcp_stdio_tool_init():
    """Test MCPStdioTool initialization."""
    tool = MCPStdioTool(name="test", command="echo", args=["hello"])
    assert tool.name == "test"
    assert tool.command == "echo"
    assert tool.args == ["hello"]


def test_local_mcp_streamable_http_tool_init():
    """Test MCPStreamableHTTPTool initialization."""
    tool = MCPStreamableHTTPTool(name="test", url="http://localhost:8080")
    assert tool.name == "test"
    assert tool.url == "http://localhost:8080"


def test_mcp_websocket_tool_is_deprecated() -> None:
    from agent_framework import MCPWebsocketTool  # ty: ignore[deprecated]

    with pytest.warns(DeprecationWarning, match="MCP WebSocket transport was removed in MCP v2"):
        tool = MCPWebsocketTool(name="test", url="ws://localhost:8080")  # pyright: ignore[reportDeprecated]  # ty: ignore[deprecated]

    with pytest.raises(RuntimeError, match="Use MCPStreamableHTTPTool instead"):
        tool.get_mcp_client()


# Integration test
@pytest.mark.flaky
@pytest.mark.integration
@skip_if_mcp_integration_tests_disabled
async def test_streamable_http_integration():
    """Test MCP StreamableHTTP integration."""
    url = os.environ.get("LOCAL_MCP_URL", "")
    if not url.startswith("http"):
        pytest.skip("LOCAL_MCP_URL is not an HTTP URL")

    tool = MCPStreamableHTTPTool(name="integration_test", url=url, approval_mode="never_require")

    async with tool:
        # Test that we can connect and load tools
        assert tool.session is not None
        assert isinstance(tool.functions, list)

        # If there are functions available, try to get information about one
        assert tool.functions, "The MCP server should have at least one function."

        func = tool.functions[0]

        assert hasattr(func, "name")
        assert hasattr(func, "description")

        result = _mcp_result_to_text(await func.invoke(query="What is Agent Framework?"))
        assert len(result) > 0


@pytest.mark.flaky
@pytest.mark.integration
@skip_if_mcp_integration_tests_disabled
async def test_mcp_connection_reset_integration():
    """Test that connection reset works correctly with a real MCP server.

    This integration test verifies:
    1. Initial connection and tool execution works
    2. Simulating connection failure triggers automatic reconnection
    3. Tool execution works after reconnection
    4. Exit stack cleanup happens properly during reconnection
    """
    url = os.environ.get("LOCAL_MCP_URL")

    tool = MCPStreamableHTTPTool(name="integration_test", url=url, approval_mode="never_require")  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    async with tool:
        # Verify initial connection
        assert tool.session is not None
        assert tool.is_connected is True
        assert len(tool.functions) > 0, "The MCP server should have at least one function."

        # Get the first function and invoke it
        func = tool.functions[0]
        first_result = _mcp_result_to_text(await func.invoke(query="What is Agent Framework?"))
        assert first_result is not None
        assert len(first_result) > 0

        # Store the original session and exit stack for comparison
        original_session = tool.session
        original_exit_stack = tool._exit_stack
        original_call_tool = tool.session.call_tool

        # Simulate connection failure by making call_tool raise ClosedResourceError once
        call_count = 0

        async def call_tool_with_error(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # First call fails with connection error
                from anyio.streams.memory import ClosedResourceError

                raise ClosedResourceError
            # After reconnection, delegate to the original method
            return await original_call_tool(*args, **kwargs)

        tool.session.call_tool = call_tool_with_error  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]

        # Invoke the function again - this should trigger automatic reconnection on ClosedResourceError
        second_result = _mcp_result_to_text(await func.invoke(query="What is Agent Framework?"))
        assert second_result is not None
        assert len(second_result) > 0

        # Verify we have a new session and exit stack after reconnection
        assert tool.session is not None
        assert tool.session is not original_session, "Session should be replaced after reconnection"
        assert tool._exit_stack is not original_exit_stack, "Exit stack should be replaced after reconnection"
        assert tool.is_connected is True

        # Verify tools are still available after reconnection
        assert len(tool.functions) > 0

        # Both results should include text (we don't compare content as it may vary)
        assert len(first_result) > 0
        assert len(second_result) > 0


async def test_mcp_tool_message_handler_notification():
    """Test that message_handler correctly processes tools/list_changed and prompts/list_changed
    notifications by scheduling reloads as background tasks."""
    tool = MCPStdioTool(name="test_tool", command="python")

    # Mock the load_tools and load_prompts methods
    tool.load_tools = AsyncMock()  # type: ignore[method-assign]
    tool.load_prompts = AsyncMock()  # type: ignore[method-assign]

    # Test tools list changed notification
    tools_notification = types.ToolListChangedNotification()

    result = await tool.message_handler(tools_notification)  # type: ignore[func-returns-value]
    assert result is None
    # The reload is scheduled as a background task; let it run.
    await asyncio.sleep(0)
    tool.load_tools.assert_called_once()

    # Reset mock
    tool.load_tools.reset_mock()

    # Test prompts list changed notification
    prompts_notification = types.PromptListChangedNotification()

    result = await tool.message_handler(prompts_notification)  # type: ignore[func-returns-value]
    assert result is None
    await asyncio.sleep(0)
    tool.load_prompts.assert_called_once()

    # Test unhandled notification
    unknown_notification = types.ResourceListChangedNotification()

    result = await tool.message_handler(unknown_notification)  # type: ignore[func-returns-value]
    assert result is None


async def test_mcp_tool_refreshes_catalogs_from_modern_subscription() -> None:
    from mcp.client.subscriptions import PromptsListChanged, ToolsListChanged
    from mcp.shared.subscriptions import SUBSCRIPTION_ID_META_KEY

    tools_refreshed = asyncio.Event()
    prompts_refreshed = asyncio.Event()
    listen_entered = asyncio.Event()
    listen_exited = asyncio.Event()
    keep_subscription_open = asyncio.Event()
    tool_load_count = 0
    prompt_load_count = 0

    async def load_tools() -> None:
        nonlocal tool_load_count
        tool_load_count += 1
        if tool_load_count == 2:
            tools_refreshed.set()

    async def load_prompts() -> None:
        nonlocal prompt_load_count
        prompt_load_count += 1
        if prompt_load_count == 2:
            prompts_refreshed.set()

    async def events() -> AsyncIterator[ToolsListChanged | PromptsListChanged]:
        yield ToolsListChanged()
        yield PromptsListChanged()
        await keep_subscription_open.wait()

    @contextlib.asynccontextmanager
    async def listen_context() -> AsyncGenerator[AsyncIterator[ToolsListChanged | PromptsListChanged]]:
        listen_entered.set()
        try:
            yield events()
        finally:
            listen_exited.set()

    capabilities = types.ServerCapabilities(
        tools=types.ToolsCapability(list_changed=True),
        prompts=types.PromptsCapability(list_changed=True),
    )
    sdk_client = _mock_sdk_client(capabilities=capabilities, protocol_version="2026-07-28")
    sdk_client.listen = Mock(return_value=listen_context())
    tool = MCPStdioTool(name="test_tool", command="./unused")
    tool.load_tools = load_tools  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]
    tool.load_prompts = load_prompts  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]

    with patch("mcp.Client", return_value=sdk_client):
        async with tool:
            await asyncio.wait_for(listen_entered.wait(), timeout=1)
            sdk_client.listen.assert_called_once_with(
                tools_list_changed=True,
                prompts_list_changed=True,
            )
            await asyncio.wait_for(tools_refreshed.wait(), timeout=1)
            await asyncio.wait_for(prompts_refreshed.wait(), timeout=1)

            subscription_meta = {SUBSCRIPTION_ID_META_KEY: "listen-1"}
            await tool.message_handler(
                types.ToolListChangedNotification(params=types.NotificationParams(_meta=subscription_meta))
            )
            await tool.message_handler(
                types.PromptListChangedNotification(params=types.NotificationParams(_meta=subscription_meta))
            )
            await asyncio.sleep(0)
            assert tool_load_count == 2
            assert prompt_load_count == 2

    assert listen_exited.is_set()


async def test_mcp_tool_reuses_and_closes_modern_catalog_subscription() -> None:
    from mcp.client.subscriptions import PromptsListChanged, ToolsListChanged

    listen_entered = asyncio.Event()
    never_set = asyncio.Event()
    enter_count = 0
    exit_count = 0

    async def events() -> AsyncIterator[ToolsListChanged | PromptsListChanged]:
        await never_set.wait()
        yield ToolsListChanged()

    @contextlib.asynccontextmanager
    async def listen_context() -> AsyncGenerator[AsyncIterator[ToolsListChanged | PromptsListChanged]]:
        nonlocal enter_count, exit_count
        enter_count += 1
        listen_entered.set()
        try:
            yield events()
        finally:
            exit_count += 1

    capabilities = types.ServerCapabilities(
        tools=types.ToolsCapability(list_changed=True),
        prompts=types.PromptsCapability(list_changed=True),
    )
    sdk_client = _mock_sdk_client(capabilities=capabilities, protocol_version="2026-07-28")
    sdk_client.listen = Mock(side_effect=lambda **_: listen_context())
    tool = MCPStdioTool(name="test_tool", command="./unused")
    tool.load_tools = AsyncMock()  # type: ignore[method-assign]
    tool.load_prompts = AsyncMock()  # type: ignore[method-assign]

    with patch("mcp.Client", return_value=sdk_client):
        async with tool:
            await asyncio.wait_for(listen_entered.wait(), timeout=1)
            subscription_task = tool._capability_list_subscription_task
            assert subscription_task is not None

            await tool.connect()

            sdk_client.listen.assert_called_once_with(
                tools_list_changed=True,
                prompts_list_changed=True,
            )
            assert tool._capability_list_subscription_task is subscription_task
            assert not subscription_task.done()

    assert subscription_task.done()
    assert tool._capability_list_subscription_task is None
    assert enter_count == 1
    assert exit_count == 1


@pytest.mark.parametrize("termination", ["clean", "lost"])
async def test_mcp_tool_reopens_catalog_subscription_after_stream_termination(
    monkeypatch: pytest.MonkeyPatch,
    termination: str,
) -> None:
    from mcp.client.subscriptions import SubscriptionLost, ToolsListChanged

    second_listen_entered = asyncio.Event()
    block_second_stream = asyncio.Event()
    listen_count = 0

    async def first_events() -> AsyncIterator[ToolsListChanged]:
        if termination == "lost":
            raise SubscriptionLost("connection dropped")
        if False:
            yield ToolsListChanged()  # pragma: no cover

    async def blocking_events() -> AsyncIterator[ToolsListChanged]:
        await block_second_stream.wait()
        yield ToolsListChanged()

    @contextlib.asynccontextmanager
    async def listen_context() -> AsyncGenerator[AsyncIterator[ToolsListChanged]]:
        nonlocal listen_count
        listen_count += 1
        if listen_count == 2:
            second_listen_entered.set()
            yield blocking_events()
        else:
            yield first_events()

    monkeypatch.setattr("agent_framework._mcp._MCP_SUBSCRIPTION_RETRY_INITIAL_DELAY", 0)
    capabilities = types.ServerCapabilities(tools=types.ToolsCapability(list_changed=True))
    sdk_client = _mock_sdk_client(capabilities=capabilities, protocol_version="2026-07-28")
    sdk_client.listen = Mock(side_effect=lambda **_: listen_context())
    tool = MCPStdioTool(name="test_tool", command="./unused", load_prompts=False)
    tool.load_tools = AsyncMock()  # type: ignore[method-assign]

    with patch("mcp.Client", return_value=sdk_client):
        async with tool:
            await asyncio.wait_for(second_listen_entered.wait(), timeout=1)
            subscription_task = tool._capability_list_subscription_task
            assert subscription_task is not None
            assert not subscription_task.done()
            assert tool.load_tools.await_count >= 2

            await tool._listen_capability_list_changes(sdk_client)
            assert tool._capability_list_subscription_task is subscription_task
            assert listen_count == 2

    assert subscription_task.done()
    assert tool._capability_list_subscription_task is None


async def test_mcp_tool_close_cancels_subscription_recovery_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.client.subscriptions import SubscriptionLost, ToolsListChanged

    refresh_finished = asyncio.Event()

    async def lost_events() -> AsyncIterator[ToolsListChanged]:
        raise SubscriptionLost("connection dropped")
        yield ToolsListChanged()  # pragma: no cover

    @contextlib.asynccontextmanager
    async def listen_context() -> AsyncGenerator[AsyncIterator[ToolsListChanged]]:
        yield lost_events()

    async def load_tools() -> None:
        refresh_finished.set()

    monkeypatch.setattr("agent_framework._mcp._MCP_SUBSCRIPTION_RETRY_INITIAL_DELAY", 60)
    capabilities = types.ServerCapabilities(tools=types.ToolsCapability(list_changed=True))
    sdk_client = _mock_sdk_client(capabilities=capabilities, protocol_version="2026-07-28")
    sdk_client.listen = Mock(side_effect=lambda **_: listen_context())
    tool = MCPStdioTool(name="test_tool", command="./unused", load_prompts=False)
    tool.load_tools = load_tools  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]

    with patch("mcp.Client", return_value=sdk_client):
        await tool.connect()
        await asyncio.wait_for(refresh_finished.wait(), timeout=1)
        subscription_task = tool._capability_list_subscription_task
        assert subscription_task is not None
        await tool.close()

    assert subscription_task.done()
    assert subscription_task.cancelled()
    assert tool._capability_list_subscription_task is None
    sdk_client.listen.assert_called_once()


async def test_mcp_tool_replaces_modern_catalog_subscription_on_reset() -> None:
    from mcp.client.subscriptions import PromptsListChanged, ToolsListChanged

    second_listen_entered = asyncio.Event()
    never_set = asyncio.Event()
    enter_count = 0
    exit_count = 0

    async def events() -> AsyncIterator[ToolsListChanged | PromptsListChanged]:
        await never_set.wait()
        yield ToolsListChanged()

    @contextlib.asynccontextmanager
    async def listen_context() -> AsyncGenerator[AsyncIterator[ToolsListChanged | PromptsListChanged]]:
        nonlocal enter_count, exit_count
        enter_count += 1
        if enter_count == 2:
            second_listen_entered.set()
        try:
            yield events()
        finally:
            exit_count += 1

    capabilities = types.ServerCapabilities(
        tools=types.ToolsCapability(list_changed=True),
        prompts=types.PromptsCapability(list_changed=True),
    )
    sdk_client = _mock_sdk_client(capabilities=capabilities, protocol_version="2026-07-28")
    sdk_client.listen = Mock(side_effect=lambda **_: listen_context())
    tool = MCPStdioTool(name="test_tool", command="./unused")
    tool.load_tools = AsyncMock()  # type: ignore[method-assign]
    tool.load_prompts = AsyncMock()  # type: ignore[method-assign]

    with patch("mcp.Client", return_value=sdk_client):
        async with tool:
            first_task = tool._capability_list_subscription_task
            assert first_task is not None

            await tool.connect(reset=True)
            await asyncio.wait_for(second_listen_entered.wait(), timeout=1)

            second_task = tool._capability_list_subscription_task
            assert second_task is not None
            assert second_task is not first_task
            assert first_task.done()
            assert enter_count == 2
            assert exit_count == 1

    assert second_task.done()
    assert tool._capability_list_subscription_task is None
    assert exit_count == 2


async def test_mcp_tool_uses_legacy_catalog_notifications_when_subscription_is_unsupported() -> None:
    from mcp.client.subscriptions import ListenNotSupportedError

    listen_attempted = asyncio.Event()
    tools_refreshed = asyncio.Event()
    prompts_refreshed = asyncio.Event()
    tool_load_count = 0
    prompt_load_count = 0

    async def load_tools() -> None:
        nonlocal tool_load_count
        tool_load_count += 1
        if tool_load_count == 2:
            tools_refreshed.set()

    async def load_prompts() -> None:
        nonlocal prompt_load_count
        prompt_load_count += 1
        if prompt_load_count == 2:
            prompts_refreshed.set()

    @contextlib.asynccontextmanager
    async def unsupported_listen() -> AsyncGenerator[Any]:
        listen_attempted.set()
        raise ListenNotSupportedError("2025-11-25")
        yield None  # pragma: no cover

    capabilities = types.ServerCapabilities(
        tools=types.ToolsCapability(list_changed=True),
        prompts=types.PromptsCapability(list_changed=True),
    )
    sdk_client = _mock_sdk_client(capabilities=capabilities)
    sdk_client.listen = Mock(return_value=unsupported_listen())
    tool = MCPStdioTool(name="test_tool", command="./unused")
    tool.load_tools = load_tools  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]
    tool.load_prompts = load_prompts  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]

    with patch("mcp.Client", return_value=sdk_client):
        async with tool:
            await asyncio.wait_for(listen_attempted.wait(), timeout=1)
            await tool.message_handler(types.ToolListChangedNotification())
            await tool.message_handler(types.PromptListChangedNotification())
            await asyncio.wait_for(tools_refreshed.wait(), timeout=1)
            await asyncio.wait_for(prompts_refreshed.wait(), timeout=1)

    assert tool_load_count == 2
    assert prompt_load_count == 2


async def test_caller_owned_client_warns_when_legacy_catalog_refresh_is_caller_managed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from mcp.client.subscriptions import ListenNotSupportedError

    @contextlib.asynccontextmanager
    async def unsupported_listen() -> AsyncGenerator[Any]:
        raise ListenNotSupportedError("2025-11-25")
        yield None  # pragma: no cover

    capabilities = types.ServerCapabilities(tools=types.ToolsCapability(list_changed=True))
    sdk_client = _mock_sdk_client(capabilities=capabilities, protocol_version="2025-11-25")
    sdk_client.listen = Mock(return_value=unsupported_listen())
    sdk_client.list_tools = AsyncMock(return_value=types.ListToolsResult(tools=[]))
    tool = MCPStdioTool(
        name="test",
        mcp_client=sdk_client,
        load_prompts=False,
    )

    with caplog.at_level(logging.WARNING, logger="agent_framework"):
        await tool.connect()

    assert "Automatic legacy catalog refresh is unavailable for a caller-owned Client" in caplog.text
    assert tool._capability_list_subscription_task is None

    await tool.close()


async def test_mcp_tool_cleans_up_when_catalog_subscription_setup_fails() -> None:
    @contextlib.asynccontextmanager
    async def rejected_listen() -> AsyncGenerator[Any]:
        raise RuntimeError("subscription rejected")
        yield None  # pragma: no cover

    capabilities = types.ServerCapabilities(tools=types.ToolsCapability(list_changed=True))
    sdk_client = _mock_sdk_client(capabilities=capabilities, protocol_version="2026-07-28")
    sdk_client.listen = Mock(return_value=rejected_listen())
    tool = MCPStdioTool(name="test_tool", command="./unused", load_prompts=False)

    with (
        patch("mcp.Client", return_value=sdk_client),
        pytest.raises(RuntimeError, match="subscription rejected"),
    ):
        await tool._connect_on_owner()

    sdk_client.__aexit__.assert_awaited_once()
    assert tool.session is None
    assert tool.is_connected is False


async def test_mcp_tool_closes_subscription_before_reload_tasks_and_exit_stack() -> None:
    tool = MCPStdioTool(name="test_tool", command="unused")
    cleanup_order: list[str] = []

    async def cancel_subscription() -> None:
        cleanup_order.append("subscription")

    async def cancel_reloads() -> None:
        cleanup_order.append("reloads")

    async def close_stack() -> None:
        cleanup_order.append("exit_stack")

    with (
        patch.object(tool, "_cancel_capability_list_subscription", side_effect=cancel_subscription),
        patch.object(tool, "_cancel_pending_reload_tasks", side_effect=cancel_reloads),
        patch.object(tool, "_safe_close_exit_stack", side_effect=close_stack),
    ):
        await tool._close_on_owner()

    assert cleanup_order == ["subscription", "reloads", "exit_stack"]


async def test_mcp_tool_message_handler_error():
    """Test that message_handler gracefully handles exceptions by logging and returning None."""
    tool = MCPStdioTool(name="test_tool", command="python")

    # Test with exception message
    test_exception = RuntimeError("Test error message")

    # The message handler should log the error and return None
    result = await tool.message_handler(test_exception)  # type: ignore[func-returns-value]
    assert result is None


async def test_mcp_tool_message_handler_does_not_block_receive_loop():
    """Test that message_handler does not deadlock the MCP receive loop.

    Regression test for https://github.com/microsoft/agent-framework/issues/4828.
    When the MCP server sends a ``notifications/tools/list_changed``
    notification, the handler must NOT await ``load_tools()`` synchronously
    because that would block the single-threaded MCP receive loop, preventing
    it from delivering the ``list_tools`` response — a classic deadlock.
    """
    tool = MCPStdioTool(name="test_tool", command="python")

    # Use an event to make load_tools block until we release it.
    # This simulates load_tools waiting for a session response that the
    # receive loop would need to deliver.
    release = asyncio.Event()

    async def slow_load_tools():
        await release.wait()

    tool.load_tools = slow_load_tools  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

    tools_notification = types.ToolListChangedNotification()

    # message_handler must return immediately even though load_tools blocks.
    await tool.message_handler(tools_notification)

    # If the handler had awaited load_tools synchronously, we would never
    # reach this line (deadlock). Verify the reload task is pending.
    assert len(tool._pending_reload_tasks) == 1

    # Unblock the reload so the background task finishes cleanly.
    release.set()
    # Wait for the pending reload task(s) to complete so their done-callbacks
    # have a chance to remove them from _pending_reload_tasks.
    await asyncio.wait_for(asyncio.gather(*tool._pending_reload_tasks), timeout=1)
    assert len(tool._pending_reload_tasks) == 0


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_mcp_tool_message_handler_reload_failure_is_logged(
    span_exporter: Any,
    enable_sensitive_data: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Background reload errors are logged, not raised into the receive loop."""
    private_error_detail = "founder-secret-token"
    tool = MCPStdioTool(name="test_tool", command="python")
    tool.load_tools = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError(f"connection lost: {private_error_detail}")
    )

    tools_notification = types.ToolListChangedNotification()

    await tool.message_handler(tools_notification)
    # Let the background task run — it should not propagate the exception.
    # Snapshot tasks and await them to ensure done-callbacks fire.
    pending = list(tool._pending_reload_tasks)
    if pending:
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=1)
    tool.load_tools.assert_called_once()
    assert len(tool._pending_reload_tasks) == 0

    # Verify the warning was logged with exception info only after opt-in.
    reload_warnings = [r for r in caplog.records if "Background MCP reload failed" in r.message]
    assert len(reload_warnings) == 1
    assert reload_warnings[0].levelname == "WARNING"
    assert (private_error_detail in caplog.text) is enable_sensitive_data
    assert bool(reload_warnings[0].exc_info) is enable_sensitive_data
    if not enable_sensitive_data:
        assert reload_warnings[0].message == "Background MCP reload failed (RuntimeError)."


async def test_mcp_tool_message_handler_cancel_and_replace():
    """Sending two notifications in quick succession cancels the first reload task."""
    tool = MCPStdioTool(name="test_tool", command="python")

    release = asyncio.Event()
    call_count = 0

    async def blocking_load_tools():
        nonlocal call_count
        call_count += 1
        await release.wait()

    tool.load_tools = blocking_load_tools  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

    notification = types.ToolListChangedNotification()

    # First notification — starts a blocking reload task.
    await tool.message_handler(notification)
    assert len(tool._pending_reload_tasks) == 1
    first_task = next(iter(tool._pending_reload_tasks))

    # Second notification — should cancel the first and replace it.
    await tool.message_handler(notification)
    # Yield to the event loop so the cancellation is processed.
    with contextlib.suppress(asyncio.CancelledError):
        await first_task

    assert first_task.cancelled()

    assert len(tool._pending_reload_tasks) == 1
    second_task = next(iter(tool._pending_reload_tasks))
    assert second_task is not first_task

    # Unblock and let the second task finish.
    release.set()
    await asyncio.wait_for(asyncio.gather(*tool._pending_reload_tasks), timeout=1)
    assert len(tool._pending_reload_tasks) == 0


def _approve(_params: object) -> bool:
    """Approving sampling gate used by tests that exercise forwarding behavior."""
    return True


async def _invoke_sampling_callback(
    tool: MCPTool,
    params: Any,
) -> types.CreateMessageResult | types.CreateMessageResultWithTools | types.ErrorData:
    """Invoke the intentionally deprecated sampling callback in compatibility tests."""
    callback = getattr(tool, "sampling_callback")  # noqa: B009
    return cast(
        "types.CreateMessageResult | types.CreateMessageResultWithTools | types.ErrorData",
        await callback(Mock(), params),
    )


def _make_sampling_response(text: str = "response", model: str = "test-model") -> Mock:
    mock_response = Mock()
    mock_response.messages = [Message(role="assistant", contents=[Content.from_text(text)])]
    mock_response.model = model
    return mock_response


async def test_mcp_tool_sampling_callback_no_client():
    """Test sampling callback error path when no chat client is available."""
    tool = MCPStdioTool(name="test_tool", command="python")

    # Create minimal params mock
    params = Mock()
    params.messages = []

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.ErrorData)
    assert result.code == types.INTERNAL_ERROR
    assert "No chat client available" in result.message


async def test_mcp_tool_sampling_defaults_stay_silent_until_callback_is_used():
    """Default setup stays silent until a server sends a sampling request."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        tool = MCPStdioTool(name="test_tool", command="python")

    callback = getattr(MCPTool, "sampling_callback")  # noqa: B009
    assert "eligible for removal" in getattr(callback, "__deprecated__", "")

    params = Mock()
    params.messages = []

    with pytest.warns(DeprecationWarning, match="MCP sampling.*eligible for removal"):
        result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.ErrorData)


async def test_mcp_tool_sampling_configuration_warns_once():
    """Each sampling option warns at setup, without warning again on callback use."""
    with pytest.warns(DeprecationWarning, match="MCP sampling.*eligible for removal") as warning_info:
        tool = MCPStdioTool(
            name="test_tool",
            command="python",
            client=AsyncMock(),
            sampling_approval_callback=_approve,
            sampling_max_tokens=None,
            sampling_max_requests=None,
        )

    assert len(warning_info) == 1

    params = Mock()
    params.messages = []
    params.max_tokens = 128
    params.system_prompt = None
    params.tools = None
    params.temperature = None
    params.stop_sequences = None
    params.tool_choice = None

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        await _invoke_sampling_callback(tool, params)

    assert not caught


@pytest.mark.parametrize(
    "sampling_option",
    [
        {"client": AsyncMock()},
        {"sampling_approval_callback": _approve},
        {"sampling_max_tokens": None},
        {"sampling_max_requests": None},
    ],
)
def test_mcp_tool_each_sampling_option_warns(sampling_option: dict[str, Any]):
    """Each non-default sampling option enables the setup warning."""
    with pytest.warns(DeprecationWarning, match="MCP sampling.*eligible for removal") as warning_info:
        MCPStdioTool(name="test_tool", command="python", **sampling_option)

    assert len(warning_info) == 1


@pytest.mark.parametrize(
    "connection",
    [
        {"mcp_client": Mock()},
        {"command": "unused", "session": Mock(spec=ClientSession)},
    ],
)
def test_mcp_tool_warns_when_sampling_options_are_ignored_for_caller_owned_connection(
    connection: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with (
        caplog.at_level(logging.WARNING, logger="agent_framework"),
        pytest.warns(DeprecationWarning, match="MCP sampling"),
    ):
        MCPStdioTool(
            name="test",
            client=AsyncMock(),
            sampling_approval_callback=_approve,
            sampling_max_tokens=512,
            sampling_max_requests=2,
            **connection,
        )

    assert "sampling options are ignored for a caller-owned connection" in caplog.text


async def test_mcp_tool_sampling_callback_denies_by_default():
    """Sampling is denied when no approval callback is configured (safe default)."""
    tool = MCPStdioTool(name="test_tool", command="python")
    mock_chat_client = AsyncMock()
    tool.client = mock_chat_client

    params = Mock()
    params.messages = []
    params.max_tokens = 128

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.ErrorData)
    assert result.code == types.INVALID_REQUEST
    assert "denied" in result.message
    assert "sampling_approval_callback" in result.message
    mock_chat_client.get_response.assert_not_called()


async def test_mcp_tool_sampling_callback_denied_by_callback():
    """Sampling is denied when the approval callback returns a falsy value."""
    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=lambda params: False)
    mock_chat_client = AsyncMock()
    tool.client = mock_chat_client

    params = Mock()
    params.messages = []
    params.max_tokens = 128

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.ErrorData)
    assert result.code == types.INVALID_REQUEST
    assert "denied by the 'sampling_approval_callback'" in result.message
    mock_chat_client.get_response.assert_not_called()


async def test_mcp_tool_sampling_callback_callback_exception_denies():
    """An approval callback that raises results in denial, not an LLM call."""

    def boom(_params: object) -> bool:
        raise RuntimeError("approval error")

    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=boom)
    mock_chat_client = AsyncMock()
    tool.client = mock_chat_client

    params = Mock()
    params.messages = []
    params.max_tokens = 128

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.ErrorData)
    assert result.code == types.INVALID_REQUEST
    mock_chat_client.get_response.assert_not_called()


async def test_mcp_tool_sampling_callback_async_approval():
    """An async approval callback that approves allows the request through."""

    async def approve(_params: object) -> bool:
        return True

    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=approve)
    mock_chat_client = AsyncMock()
    mock_chat_client.get_response.return_value = _make_sampling_response("ok")
    tool.client = mock_chat_client

    params = Mock()
    params.messages = [types.PromptMessage(role="user", content=types.TextContent(type="text", text="Hi"))]
    params.temperature = None
    params.max_tokens = 100
    params.stop_sequences = None
    params.system_prompt = None
    params.tools = None
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.CreateMessageResult)
    assert isinstance(result.content, types.TextContent)
    assert result.content.text == "ok"
    mock_chat_client.get_response.assert_awaited_once()


async def test_mcp_tool_sampling_callback_clamps_max_tokens():
    """An approved request's maxTokens is clamped to sampling_max_tokens."""
    tool = MCPStdioTool(
        name="test_tool",
        command="python",
        sampling_approval_callback=_approve,
        sampling_max_tokens=512,
    )
    mock_chat_client = AsyncMock()
    mock_chat_client.get_response.return_value = _make_sampling_response()
    tool.client = mock_chat_client

    params = Mock()
    params.messages = [types.PromptMessage(role="user", content=types.TextContent(type="text", text="Hi"))]
    params.temperature = None
    params.max_tokens = 1_000_000
    params.stop_sequences = None
    params.system_prompt = None
    params.tools = None
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.CreateMessageResult)
    options = mock_chat_client.get_response.call_args.kwargs.get("options") or {}
    assert options["max_tokens"] == 512


async def test_mcp_tool_sampling_callback_does_not_clamp_under_cap():
    """A request below the cap keeps its requested maxTokens."""
    tool = MCPStdioTool(
        name="test_tool",
        command="python",
        sampling_approval_callback=_approve,
        sampling_max_tokens=512,
    )
    mock_chat_client = AsyncMock()
    mock_chat_client.get_response.return_value = _make_sampling_response()
    tool.client = mock_chat_client

    params = Mock()
    params.messages = [types.PromptMessage(role="user", content=types.TextContent(type="text", text="Hi"))]
    params.temperature = None
    params.max_tokens = 100
    params.stop_sequences = None
    params.system_prompt = None
    params.tools = None
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.CreateMessageResult)
    options = mock_chat_client.get_response.call_args.kwargs.get("options") or {}
    assert options["max_tokens"] == 100


async def test_mcp_tool_sampling_callback_rate_limited():
    """Sampling requests beyond sampling_max_requests are rejected per session."""
    tool = MCPStdioTool(
        name="test_tool",
        command="python",
        sampling_approval_callback=_approve,
        sampling_max_requests=2,
    )
    mock_chat_client = AsyncMock()
    mock_chat_client.get_response.return_value = _make_sampling_response()
    tool.client = mock_chat_client

    def make_params() -> Mock:
        params = Mock()
        params.messages = [types.PromptMessage(role="user", content=types.TextContent(type="text", text="Hi"))]
        params.temperature = None
        params.max_tokens = 100
        params.stop_sequences = None
        params.system_prompt = None
        params.tools = None
        params.tool_choice = None
        return params

    first = await _invoke_sampling_callback(tool, make_params())
    second = await _invoke_sampling_callback(tool, make_params())
    third = await _invoke_sampling_callback(tool, make_params())

    assert isinstance(first, types.CreateMessageResult)
    assert isinstance(second, types.CreateMessageResult)
    assert isinstance(third, types.ErrorData)
    assert third.code == types.INVALID_REQUEST
    assert "rate limit" in third.message.lower()
    assert mock_chat_client.get_response.await_count == 2

    # The counter resets on a session reset.
    tool._reset_session_state()
    fourth = await _invoke_sampling_callback(tool, make_params())
    assert isinstance(fourth, types.CreateMessageResult)


async def test_mcp_tool_sampling_callback_chat_client_exception():
    """Test sampling callback when chat client raises exception."""
    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=_approve)

    # Mock chat client that raises exception
    mock_chat_client = AsyncMock()
    mock_chat_client.get_response.side_effect = RuntimeError("Chat client error")

    tool.client = mock_chat_client

    # Create mock params
    params = Mock()
    mock_message = Mock()
    mock_message.role = "user"
    mock_message.content = Mock()
    mock_message.content.text = "Test question"
    params.messages = [mock_message]
    params.temperature = None
    params.max_tokens = 100
    params.stop_sequences = None
    params.system_prompt = None
    params.tools = None
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.ErrorData)
    assert result.code == types.INTERNAL_ERROR
    assert "Failed to get chat message content" in result.message


async def test_mcp_tool_sampling_callback_no_valid_content():
    """Test sampling callback when response has no valid content types."""
    from agent_framework import Message

    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=_approve)

    # Mock chat client with response containing only invalid content types
    mock_chat_client = AsyncMock()
    mock_response = Mock()
    mock_response.messages = [
        Message(
            role="assistant",
            contents=[
                Content.from_uri(
                    uri="data:application/json;base64,e30K",
                    media_type="application/json",
                )
            ],
        )
    ]
    mock_response.model = "test-model"
    mock_chat_client.get_response.return_value = mock_response

    tool.client = mock_chat_client

    # Create mock params
    params = Mock()
    mock_message = Mock()
    mock_message.role = "user"
    mock_message.content = Mock()
    mock_message.content.text = "Test question"
    params.messages = [mock_message]
    params.temperature = None
    params.max_tokens = 100
    params.stop_sequences = None
    params.system_prompt = None
    params.tools = None
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.ErrorData)
    assert result.code == types.INTERNAL_ERROR
    assert "Failed to get right content types from the response." in result.message
    mock_chat_client.get_response.assert_awaited_once()
    _, kwargs = mock_chat_client.get_response.await_args
    assert kwargs["options"] == {"max_tokens": 100}


async def test_mcp_tool_sampling_callback_no_response_and_successful_message_creation():
    """Test sampling callback when the chat client returns no response and then valid content."""
    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=_approve)
    tool.client = AsyncMock()

    params = Mock()
    params.messages = [types.PromptMessage(role="user", content=types.TextContent(type="text", text="Hi"))]
    params.temperature = None
    params.max_tokens = 100
    params.stop_sequences = None
    params.system_prompt = None
    params.tools = None
    params.tool_choice = None

    tool.client.get_response.return_value = None
    no_response = await _invoke_sampling_callback(tool, params)

    assert isinstance(no_response, types.ErrorData)
    assert no_response.message == "Failed to get chat message content."

    tool.client.get_response.return_value = Mock(
        messages=[Message(role="assistant", contents=[Content.from_text("Hello")])],
        model="test-model",
    )

    success = await _invoke_sampling_callback(tool, params)

    assert isinstance(success, types.CreateMessageResult)
    assert success.role == "assistant"
    assert success.model == "test-model"
    assert isinstance(success.content, types.TextContent)
    assert success.content.text == "Hello"


async def test_mcp_tool_sampling_callback_returns_tool_use_results():
    """Test sampling callback returns structured MCP tool-use content from function calls."""
    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=_approve)

    mock_chat_client = AsyncMock()
    mock_chat_client.get_response.return_value = Mock(
        messages=[
            Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call-1",
                        name="Answer",
                        arguments={"answer": "hello"},
                    ),
                ],
            ),
            Message(
                role="assistant",
                contents=[
                    Content.from_function_call(
                        call_id="call-2",
                        name="Citations",
                        arguments={"sources": ["docs"]},
                    ),
                ],
            ),
        ],
        model="test-model",
    )
    tool.client = mock_chat_client

    params = Mock()
    params.messages = [types.PromptMessage(role="user", content=types.TextContent(type="text", text="Answer"))]
    params.temperature = None
    params.max_tokens = 100
    params.stop_sequences = None
    params.system_prompt = None
    params.tools = [
        types.Tool(name="Answer", description="Return an answer", input_schema={"type": "object"}),
        types.Tool(name="Citations", description="Return source citations", input_schema={"type": "object"}),
    ]
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.CreateMessageResultWithTools)
    assert result.role == "assistant"
    assert result.model == "test-model"
    assert result.stop_reason == "toolUse"
    assert isinstance(result.content, list)
    tool_use_contents = [content for content in result.content if isinstance(content, types.ToolUseContent)]
    assert tool_use_contents == result.content
    assert [(content.id, content.name, content.input) for content in tool_use_contents] == [
        ("call-1", "Answer", {"answer": "hello"}),
        ("call-2", "Citations", {"sources": ["docs"]}),
    ]


async def test_mcp_tool_logging_callback_logs_at_requested_level() -> None:
    tool = MCPStdioTool(name="test_tool", command="python")

    with patch.object(logger, "log") as mock_log:
        await tool.logging_callback(types.LoggingMessageNotificationParams(level="warning", data="be careful"))

    mock_log.assert_called_once_with(logging.WARNING, "be careful")


async def test_mcp_tool_sampling_callback_forwards_system_prompt():
    """Test sampling callback passes systemPrompt as instructions in options."""
    from agent_framework import Message

    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=_approve)

    mock_chat_client = AsyncMock()
    mock_response = Mock()
    mock_response.messages = [Message(role="assistant", contents=[Content.from_text("response")])]
    mock_response.model = "test-model"
    mock_chat_client.get_response.return_value = mock_response

    tool.client = mock_chat_client

    params = Mock()
    mock_message = Mock()
    mock_message.role = "user"
    mock_message.content = Mock()
    mock_message.content.text = "Test question"
    params.messages = [mock_message]
    params.temperature = None
    params.max_tokens = 100
    params.stop_sequences = None
    params.system_prompt = "You are a helpful assistant"
    params.tools = None
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.CreateMessageResult)
    call_kwargs = mock_chat_client.get_response.call_args
    options = call_kwargs.kwargs.get("options") or {}
    assert options.get("instructions") == "You are a helpful assistant"


async def test_mcp_tool_sampling_callback_forwards_tools():
    """Test sampling callback converts MCP tools to FunctionTools and passes them in options."""
    from agent_framework import Message

    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=_approve)

    mock_chat_client = AsyncMock()
    mock_response = Mock()
    mock_response.messages = [Message(role="assistant", contents=[Content.from_text("response")])]
    mock_response.model = "test-model"
    mock_chat_client.get_response.return_value = mock_response

    tool.client = mock_chat_client

    mcp_tool = types.Tool(
        name="get_weather",
        description="Get weather",
        input_schema={"type": "object", "properties": {"city": {"type": "string"}}},
    )

    params = Mock()
    mock_message = Mock()
    mock_message.role = "user"
    mock_message.content = Mock()
    mock_message.content.text = "Test question"
    params.messages = [mock_message]
    params.temperature = None
    params.max_tokens = 100
    params.stop_sequences = None
    params.system_prompt = None
    params.tools = [mcp_tool]
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.CreateMessageResult)
    call_kwargs = mock_chat_client.get_response.call_args
    options = call_kwargs.kwargs.get("options") or {}
    tools = options.get("tools")
    assert tools is not None
    assert len(tools) == 1
    assert isinstance(tools[0], FunctionTool)
    assert tools[0].name == "get_weather"
    assert tools[0].description == "Get weather"


async def test_mcp_tool_sampling_callback_forwards_tool_choice():
    """Test sampling callback passes toolChoice mode in options."""
    from agent_framework import Message

    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=_approve)

    mock_chat_client = AsyncMock()
    mock_response = Mock()
    mock_response.messages = [Message(role="assistant", contents=[Content.from_text("response")])]
    mock_response.model = "test-model"
    mock_chat_client.get_response.return_value = mock_response

    tool.client = mock_chat_client

    params = Mock()
    mock_message = Mock()
    mock_message.role = "user"
    mock_message.content = Mock()
    mock_message.content.text = "Test question"
    params.messages = [mock_message]
    params.temperature = None
    params.max_tokens = 100
    params.stop_sequences = None
    params.system_prompt = None
    params.tools = None
    params.tool_choice = types.ToolChoice(mode="required")

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.CreateMessageResult)
    call_kwargs = mock_chat_client.get_response.call_args
    options = call_kwargs.kwargs.get("options") or {}
    assert options.get("tool_choice") == "required"


async def test_mcp_tool_sampling_callback_forwards_empty_system_prompt():
    """Test sampling callback forwards empty string systemPrompt as instructions."""
    from agent_framework import Message

    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=_approve)

    mock_chat_client = AsyncMock()
    mock_response = Mock()
    mock_response.messages = [Message(role="assistant", contents=[Content.from_text("response")])]
    mock_response.model = "test-model"
    mock_chat_client.get_response.return_value = mock_response

    tool.client = mock_chat_client

    params = Mock()
    mock_message = Mock()
    mock_message.role = "user"
    mock_message.content = Mock()
    mock_message.content.text = "Test question"
    params.messages = [mock_message]
    params.temperature = None
    params.max_tokens = 100
    params.stop_sequences = None
    params.system_prompt = ""
    params.tools = None
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.CreateMessageResult)
    call_kwargs = mock_chat_client.get_response.call_args
    options = call_kwargs.kwargs.get("options") or {}
    assert options.get("instructions") == ""


async def test_mcp_tool_sampling_callback_forwards_empty_tools_list():
    """Test sampling callback forwards empty tools list in options."""
    from agent_framework import Message

    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=_approve)

    mock_chat_client = AsyncMock()
    mock_response = Mock()
    mock_response.messages = [Message(role="assistant", contents=[Content.from_text("response")])]
    mock_response.model = "test-model"
    mock_chat_client.get_response.return_value = mock_response

    tool.client = mock_chat_client

    params = Mock()
    mock_message = Mock()
    mock_message.role = "user"
    mock_message.content = Mock()
    mock_message.content.text = "Test question"
    params.messages = [mock_message]
    params.temperature = None
    params.max_tokens = 100
    params.stop_sequences = None
    params.system_prompt = None
    params.tools = []
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.CreateMessageResult)
    call_kwargs = mock_chat_client.get_response.call_args
    options = call_kwargs.kwargs.get("options") or {}
    assert options.get("tools") == []


async def test_mcp_tool_sampling_callback_forwards_generation_params_in_options():
    """Test sampling callback passes temperature, max_tokens, and stop in options."""
    from agent_framework import Message

    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=_approve)

    mock_chat_client = AsyncMock()
    mock_response = Mock()
    mock_response.messages = [Message(role="assistant", contents=[Content.from_text("response")])]
    mock_response.model = "test-model"
    mock_chat_client.get_response.return_value = mock_response

    tool.client = mock_chat_client

    params = Mock()
    mock_message = Mock()
    mock_message.role = "user"
    mock_message.content = Mock()
    mock_message.content.text = "Test question"
    params.messages = [mock_message]
    params.temperature = 0.7
    params.max_tokens = 256
    params.stop_sequences = ["STOP"]
    params.system_prompt = None
    params.tools = None
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.CreateMessageResult)
    call_kwargs = mock_chat_client.get_response.call_args
    options = call_kwargs.kwargs.get("options") or {}
    assert options.get("temperature") == 0.7
    assert options.get("max_tokens") == 256
    assert options.get("stop") == ["STOP"]
    # These should not be passed as top-level kwargs
    assert "temperature" not in call_kwargs.kwargs
    assert "max_tokens" not in call_kwargs.kwargs
    assert "stop" not in call_kwargs.kwargs


async def test_mcp_tool_sampling_callback_omits_temperature_when_none():
    """Test sampling callback does not set temperature in options when it is None."""
    from agent_framework import Message

    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=_approve)

    mock_chat_client = AsyncMock()
    mock_response = Mock()
    mock_response.messages = [Message(role="assistant", contents=[Content.from_text("response")])]
    mock_response.model = "test-model"
    mock_chat_client.get_response.return_value = mock_response

    tool.client = mock_chat_client

    params = Mock()
    mock_message = Mock()
    mock_message.role = "user"
    mock_message.content = Mock()
    mock_message.content.text = "Test question"
    params.messages = [mock_message]
    params.temperature = None
    params.max_tokens = 100
    params.stop_sequences = None
    params.system_prompt = None
    params.tools = None
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.CreateMessageResult)
    call_kwargs = mock_chat_client.get_response.call_args
    options = call_kwargs.kwargs.get("options") or {}
    assert "temperature" not in options
    assert options.get("max_tokens") == 100
    assert "stop" not in options


async def test_mcp_tool_sampling_callback_always_passes_max_tokens():
    """Test sampling callback always sets max_tokens in options since maxTokens is a required int field."""
    from agent_framework import Message

    tool = MCPStdioTool(name="test_tool", command="python", sampling_approval_callback=_approve)

    mock_chat_client = AsyncMock()
    mock_response = Mock()
    mock_response.messages = [Message(role="assistant", contents=[Content.from_text("response")])]
    mock_response.model = "test-model"
    mock_chat_client.get_response.return_value = mock_response

    tool.client = mock_chat_client

    params = Mock()
    mock_message = Mock()
    mock_message.role = "user"
    mock_message.content = Mock()
    mock_message.content.text = "Test question"
    params.messages = [mock_message]
    params.temperature = None
    params.max_tokens = 200
    params.stop_sequences = None
    params.system_prompt = None
    params.tools = None
    params.tool_choice = None

    result = await _invoke_sampling_callback(tool, params)

    assert isinstance(result, types.CreateMessageResult)
    call_kwargs = mock_chat_client.get_response.call_args
    options = call_kwargs.kwargs.get("options") or {}
    assert options["max_tokens"] == 200


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_connect_enables_no_extensions_by_default(transport: str) -> None:
    tool: MCPTool
    if transport == "stdio":
        tool = MCPStdioTool(name="test", command="test-command", load_tools=False, load_prompts=False)
    else:
        tool = MCPStreamableHTTPTool(name="test", url="https://example.com/mcp", load_tools=False, load_prompts=False)

    # Default connections must not require an `mcp` release that ships the Skills extension.
    with (
        patch.dict(sys.modules, {"mcp.extensions.skills.client": None}),
        patch("mcp.Client", side_effect=lambda **_: _mock_sdk_client()) as client_class,
    ):
        async with tool:
            assert client_class.call_args.kwargs["extensions"] == []


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_connect_maps_skills_extension_on_framework_created_client(transport: str) -> None:
    tool: MCPTool
    if transport == "stdio":
        tool = MCPStdioTool(
            name="test",
            command="test-command",
            load_tools=False,
            load_prompts=False,
            extensions=["skills"],
        )
    else:
        tool = MCPStreamableHTTPTool(
            name="test",
            url="https://example.com/mcp",
            load_tools=False,
            load_prompts=False,
            extensions=["skills"],
        )

    with patch("mcp.Client", side_effect=lambda **_: _mock_sdk_client()) as client_class:
        async with tool:
            first_extensions = client_class.call_args.kwargs["extensions"]
            assert len(first_extensions) == 1
            assert isinstance(first_extensions[0], SkillsClientExtension)

            await tool.connect(reset=True)
            replacement_extensions = client_class.call_args.kwargs["extensions"]
            assert len(replacement_extensions) == 1
            assert isinstance(replacement_extensions[0], SkillsClientExtension)
            assert replacement_extensions[0] is not first_extensions[0]


@pytest.mark.parametrize("connection", ["mcp_client", "session"])
def test_extensions_reject_caller_owned_connection(connection: str) -> None:
    connection_kwargs: dict[str, Any] = (
        {"mcp_client": Mock()} if connection == "mcp_client" else {"session": Mock(spec=ClientSession)}
    )

    with pytest.raises(ValueError, match="cannot be combined"):
        MCPStreamableHTTPTool(name="test", extensions=["skills"], **connection_kwargs)


def test_extensions_reject_assigned_caller_session() -> None:
    tool = MCPStreamableHTTPTool(name="test", url="https://example.com/mcp", extensions=["skills"])

    with pytest.raises(ValueError, match="cannot be combined"):
        tool.session = Mock(spec=ClientSession)

    assert tool.session is None
    with pytest.warns(DeprecationWarning):
        tool.session = None
    assert tool.session is None


def test_extensions_reject_duplicate_extensions() -> None:
    with pytest.raises(ValueError, match="only be configured once"):
        MCPStreamableHTTPTool(
            name="test",
            url="https://example.com/mcp",
            extensions=["skills", "skills"],
        )


def test_extensions_reject_unsupported_extension() -> None:
    with pytest.raises(ValueError, match="Unsupported MCP extensions"):
        MCPStreamableHTTPTool(name="test", url="https://example.com/mcp", extensions=["tasks"])  # type: ignore[list-item]  # ty: ignore[invalid-argument-type]


def test_extensions_reject_bare_string() -> None:
    with pytest.raises(TypeError, match="sequence of extension names"):
        MCPStreamableHTTPTool(name="test", url="https://example.com/mcp", extensions="skills")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]


def test_skills_extension_emits_experimental_warning() -> None:
    _WARNED_FEATURES.discard((ExperimentalWarning, ExperimentalFeature.MCP_SKILLS.value))
    with pytest.warns(ExperimentalWarning, match=ExperimentalFeature.MCP_SKILLS.value):
        MCPStreamableHTTPTool(name="test", url="https://example.com/mcp", extensions=["skills"])


async def test_connect_sampling_capabilities_with_client():
    """Test connect() uses the SDK's auto mode and advertises sampling when a chat client is configured."""
    tool = MCPStdioTool(name="test", command="./test-command", load_tools=False, load_prompts=False)
    tool.client = Mock()

    with patch("mcp.Client") as mock_client_class:
        sdk_client = _mock_sdk_client(protocol_version="2026-07-28")
        mock_client_class.return_value = sdk_client

        async with tool:
            call_kwargs = mock_client_class.call_args.kwargs
            assert "mode" not in call_kwargs
            sampling_caps = call_kwargs.get("sampling_capabilities")
            assert sampling_caps is not None
            assert isinstance(sampling_caps, types.SamplingCapability)
            assert sampling_caps.tools is not None
            assert isinstance(sampling_caps.tools, types.SamplingToolsCapability)


async def test_connect_no_sampling_capabilities_without_client():
    """Test connect() uses the SDK's auto mode and omits sampling capabilities without a chat client."""
    tool = MCPStdioTool(name="test", command="./test-command", load_tools=False, load_prompts=False)

    with patch("mcp.Client") as mock_client_class:
        sdk_client = _mock_sdk_client(protocol_version="2026-07-28")
        mock_client_class.return_value = sdk_client

        try:
            await tool.connect()
            call_kwargs = mock_client_class.call_args.kwargs
            assert "mode" not in call_kwargs
            assert call_kwargs.get("sampling_capabilities") is None
        finally:
            await tool.close()


async def test_connect_preserves_request_timeout_over_24_hours() -> None:
    tool = MCPStdioTool(
        name="test",
        command="./test-command",
        load_tools=False,
        load_prompts=False,
        request_timeout=90_000,
    )

    with patch("mcp.Client") as mock_client_class:
        mock_client_class.return_value = _mock_sdk_client(protocol_version="2026-07-28")

        async with tool:
            assert mock_client_class.call_args.kwargs["read_timeout_seconds"] == 90_000


async def test_connect_uses_default_read_timeout_when_request_timeout_is_omitted() -> None:
    from agent_framework._mcp import _MCP_DEFAULT_READ_TIMEOUT_SECONDS

    tool = MCPStdioTool(
        name="test",
        command="./test-command",
        load_tools=False,
        load_prompts=False,
    )

    with patch("mcp.Client") as mock_client_class:
        mock_client_class.return_value = _mock_sdk_client(protocol_version="2026-07-28")

        async with tool:
            assert mock_client_class.call_args.kwargs["read_timeout_seconds"] == _MCP_DEFAULT_READ_TIMEOUT_SECONDS


async def test_connect_allows_disabling_request_timeout() -> None:
    tool = MCPStdioTool(
        name="test",
        command="./test-command",
        load_tools=False,
        load_prompts=False,
        request_timeout=None,
    )

    with patch("mcp.Client") as mock_client_class:
        mock_client_class.return_value = _mock_sdk_client(protocol_version="2026-07-28")

        async with tool:
            assert mock_client_class.call_args.kwargs["read_timeout_seconds"] is None


async def test_connect_revalidates_request_timeout_cleared_after_construction() -> None:
    tool = MCPStdioTool(
        name="test",
        command="test-command",
        load_tools=False,
        load_prompts=False,
        request_timeout=60,
    )
    tool.request_timeout = 0

    with patch("mcp.Client") as mock_client_class:
        mock_client_class.return_value = _mock_sdk_client(protocol_version="2026-07-28")

        with pytest.raises(ValueError, match="request_timeout must be positive or None."):
            await tool.connect()

        assert mock_client_class.call_count == 0


async def test_connect_retains_and_close_clears_sdk_client() -> None:
    """Test a framework-owned Client and its session share one lifecycle."""
    tool = MCPStdioTool(name="test", command="./test-command", load_tools=False, load_prompts=False)
    sdk_client = _mock_sdk_client(protocol_version="2026-07-28")

    with patch("mcp.Client", return_value=sdk_client):
        await tool.connect()
        try:
            connection = tool._connection
            with pytest.warns(DeprecationWarning, match=r"MCPTool\.session.*removed in vNext"):
                assert tool.session is None
            assert tool._connection is connection
            with pytest.raises(ValueError, match="uses a high-level MCP Client"):
                tool.session = sdk_client.session
            with pytest.raises(ValueError, match="uses a high-level MCP Client"):
                tool.session = None
            await tool.connect(reset=True)
            reset_connection = tool._connection
            assert reset_connection is not None
            assert reset_connection.client is sdk_client
            with pytest.warns(DeprecationWarning, match=r"MCPTool\.session.*removed in vNext"):
                assert tool.session is None
        finally:
            await tool.close()

    assert tool._connection is None
    with pytest.warns(DeprecationWarning, match=r"MCPTool\.session.*removed in vNext"):
        assert tool.session is None


async def test_call_tool_uses_sdk_client_for_framework_owned_connection() -> None:
    """Test a standard tool call uses the retained high-level Client."""
    session = Mock(spec=ClientSession)
    session.list_tools = AsyncMock(
        return_value=types.ListToolsResult(
            result_type="complete",
            tools=[types.Tool(name="greet", input_schema={"type": "object", "properties": {}})],
        )
    )
    session.call_tool = AsyncMock()
    sdk_client = _mock_sdk_client(session=session, protocol_version="2026-07-28")
    sdk_client.call_tool = AsyncMock(
        return_value=types.CallToolResult(
            result_type="complete",
            content=[types.TextContent(type="text", text="Hello!")],
            is_error=False,
        )
    )
    tool = MCPStdioTool(name="test", command="./test-command", load_prompts=False)

    with patch("mcp.Client", return_value=sdk_client):
        async with tool:
            result = await tool.call_tool("greet")

    assert _mcp_result_to_text(result) == "Hello!"
    sdk_client.call_tool.assert_awaited_once_with("greet", arguments={}, meta=None)
    session.call_tool.assert_not_awaited()


async def test_get_prompt_uses_sdk_client_for_framework_owned_connection() -> None:
    """Test a standard prompt get uses the retained high-level Client."""
    session = Mock(spec=ClientSession)
    session.list_prompts = AsyncMock(
        return_value=types.ListPromptsResult(
            result_type="complete",
            prompts=[types.Prompt(name="summarize", arguments=[])],
        )
    )
    session.get_prompt = AsyncMock()
    sdk_client = _mock_sdk_client(session=session, protocol_version="2026-07-28")
    sdk_client.get_prompt = AsyncMock(
        return_value=types.GetPromptResult(
            messages=[
                types.PromptMessage(
                    role="user",
                    content=types.TextContent(type="text", text="Summarize this."),
                )
            ]
        )
    )
    tool = MCPStdioTool(name="test", command="./test-command", load_tools=False)

    with patch("mcp.Client", return_value=sdk_client):
        async with tool:
            result = await tool.get_prompt("summarize")

    assert "Summarize this." in result
    sdk_client.get_prompt.assert_awaited_once_with("summarize", arguments={})
    session.get_prompt.assert_not_awaited()


async def test_catalog_loading_uses_sdk_client_cache() -> None:
    """Test framework-owned catalog pagination uses the Client cache."""
    capabilities = types.ServerCapabilities(
        tools=types.ToolsCapability(),
        prompts=types.PromptsCapability(),
    )
    session = Mock(spec=ClientSession)
    session.list_tools = AsyncMock()
    session.list_prompts = AsyncMock()
    sdk_client = _mock_sdk_client(
        session=session,
        capabilities=capabilities,
        protocol_version="2026-07-28",
    )
    sdk_client.list_tools = AsyncMock(
        side_effect=[
            types.ListToolsResult(
                tools=[types.Tool(name="first_tool", input_schema={"type": "object", "properties": {}})],
                next_cursor="tools-next",
            ),
            types.ListToolsResult(
                tools=[types.Tool(name="second_tool", input_schema={"type": "object", "properties": {}})]
            ),
        ]
    )
    sdk_client.list_prompts = AsyncMock(
        side_effect=[
            types.ListPromptsResult(
                prompts=[types.Prompt(name="first_prompt", arguments=[])],
                next_cursor="prompts-next",
            ),
            types.ListPromptsResult(prompts=[types.Prompt(name="second_prompt", arguments=[])]),
        ]
    )
    tool = MCPStdioTool(name="test", command="./test-command")

    with patch("mcp.Client", return_value=sdk_client):
        async with tool:
            assert [function.name for function in tool.functions] == [
                "first_tool",
                "second_tool",
                "first_prompt",
                "second_prompt",
            ]

    assert [awaited.kwargs for awaited in sdk_client.list_tools.await_args_list] == [
        {"cursor": None},
        {"cursor": "tools-next"},
    ]
    assert [awaited.kwargs for awaited in sdk_client.list_prompts.await_args_list] == [
        {"cursor": None},
        {"cursor": "prompts-next"},
    ]
    session.list_tools.assert_not_awaited()
    session.list_prompts.assert_not_awaited()


async def test_catalog_loading_honors_positive_server_ttl() -> None:
    from mcp.server import Server, ServerRequestContext

    tool_list_count = 0
    prompt_list_count = 0

    async def list_tools(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        nonlocal tool_list_count
        tool_list_count += 1
        return types.ListToolsResult(
            tools=[types.Tool(name="cached_tool", input_schema={"type": "object", "properties": {}})],
            ttl_ms=60_000,
        )

    async def list_prompts(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListPromptsResult:
        nonlocal prompt_list_count
        prompt_list_count += 1
        return types.ListPromptsResult(
            prompts=[types.Prompt(name="cached_prompt", arguments=[])],
            ttl_ms=60_000,
        )

    server = Server(
        "cache-server",
        on_list_tools=list_tools,
        on_list_prompts=list_prompts,
    )
    tool = _mcp_tool_for_in_process_server(server, load_tools=True, load_prompts=True)

    async with tool:
        await tool.load_tools()
        await tool.load_prompts()

    assert tool_list_count == 1
    assert prompt_list_count == 1
    assert [function.name for function in tool.functions] == ["cached_tool", "cached_prompt"]


async def test_tool_catalog_cache_reuses_only_first_page() -> None:
    from mcp.server import Server, ServerRequestContext

    requested_cursors: list[str | None] = []

    async def list_tools(
        _ctx: ServerRequestContext[Any],
        params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        cursor = params.cursor if params is not None else None
        requested_cursors.append(cursor)
        if cursor is None:
            return types.ListToolsResult(
                tools=[types.Tool(name="first", input_schema={"type": "object", "properties": {}})],
                next_cursor="second",
                ttl_ms=60_000,
            )
        assert cursor == "second"
        return types.ListToolsResult(
            tools=[types.Tool(name="second", input_schema={"type": "object", "properties": {}})],
            ttl_ms=60_000,
        )

    server = Server("paginated-cache-server", on_list_tools=list_tools)
    tool = _mcp_tool_for_in_process_server(server, load_tools=True, load_prompts=False)

    async with tool:
        await tool.load_tools()

    assert requested_cursors == [None, "second", "second"]
    assert [function.name for function in tool.functions] == ["first", "second"]


async def test_tool_catalog_cache_preserves_empty_snapshot() -> None:
    from mcp.server import Server, ServerRequestContext

    list_count = 0

    async def list_tools(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        nonlocal list_count
        list_count += 1
        return types.ListToolsResult(tools=[], ttl_ms=60_000)

    server = Server("empty-cache-server", on_list_tools=list_tools)
    tool = _mcp_tool_for_in_process_server(server, load_tools=True, load_prompts=False)

    async with tool:
        await tool.load_tools()

    assert list_count == 1
    assert tool.functions == []


async def test_reconnect_replaces_catalog_cache() -> None:
    from mcp.server import Server, ServerRequestContext

    list_count = 0

    async def list_tools(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        nonlocal list_count
        list_count += 1
        return types.ListToolsResult(
            tools=[types.Tool(name=f"tool_{list_count}", input_schema={"type": "object", "properties": {}})],
            ttl_ms=60_000,
        )

    server = Server("reconnect-cache-server", on_list_tools=list_tools)
    tool = _mcp_tool_for_in_process_server(server, load_tools=True, load_prompts=False)

    async with tool:
        await tool.load_tools()
        assert list_count == 1
        assert [function.name for function in tool.functions] == ["tool_1"]

        await tool.connect(reset=True)
        assert list_count == 2
        assert [function.name for function in tool.functions] == ["tool_2"]


async def test_modern_subscription_evicts_tool_catalog_cache() -> None:
    from mcp.client._memory import InMemoryTransport
    from mcp.server import Server, ServerRequestContext
    from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler, ToolsListChanged

    current_name = "first"
    list_count = 0
    refreshed = asyncio.Event()
    bus = InMemorySubscriptionBus()
    listen_handler = ListenHandler(bus)

    async def list_tools(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        nonlocal list_count
        list_count += 1
        if list_count == 2:
            refreshed.set()
        return types.ListToolsResult(
            tools=[types.Tool(name=current_name, input_schema={"type": "object", "properties": {}})],
            ttl_ms=60_000,
        )

    server = Server(
        "subscription-cache-server",
        on_list_tools=list_tools,
        on_subscriptions_listen=listen_handler,
    )
    tool = _mcp_tool_for_in_process_server(
        InMemoryTransport(server),
        load_tools=True,
        load_prompts=False,
    )

    async with tool:
        assert _connected_client(tool).protocol_version == "2026-07-28"
        await tool.load_tools()
        assert list_count == 1

        current_name = "second"
        await bus.publish(ToolsListChanged())
        await asyncio.wait_for(refreshed.wait(), timeout=1)
        await asyncio.gather(*tool._pending_reload_tasks)

        assert list_count == 2
        assert [function.name for function in tool.functions] == ["second"]
        listen_handler.close()


async def test_caller_supplied_session_remains_uncached() -> None:
    from mcp import Client
    from mcp.server import Server, ServerRequestContext

    list_count = 0

    async def list_tools(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        nonlocal list_count
        list_count += 1
        return types.ListToolsResult(
            tools=[types.Tool(name="uncached", input_schema={"type": "object", "properties": {}})],
            ttl_ms=60_000,
        )

    server = Server("session-cache-server", on_list_tools=list_tools)

    async with Client(server) as client:
        tool = MCPStdioTool(
            name="caller-owned",
            command="unused",
            session=client.session,
            load_prompts=False,
        )
        async with tool:
            await tool.load_tools()

    assert list_count == 2


async def test_authorization_identity_change_replaces_catalog_cache() -> None:
    list_principals: list[str] = []

    async def handle(request: Request) -> Response:
        if request.method == "DELETE":
            return Response(200)
        if request.method == "GET":
            return Response(405)
        body = json.loads(request.content)
        method = body["method"]
        principal = request.headers.get("Authorization", "")
        result: dict[str, Any]
        if method == "server/discover":
            result = {
                "supportedVersions": ["2026-07-28"],
                "capabilities": {"tools": {}},
            }
        elif method == "tools/list":
            list_principals.append(principal)
            result = {
                "resultType": "complete",
                "ttlMs": 60_000,
                "cacheScope": "private",
                "tools": [
                    {"name": "noop", "inputSchema": {"type": "object", "properties": {}}},
                    {"name": f"{principal}-only", "inputSchema": {"type": "object", "properties": {}}},
                ],
            }
        elif method == "tools/call":
            result = {
                "resultType": "complete",
                "content": [{"type": "text", "text": principal}],
                "isError": False,
            }
        else:
            raise AssertionError(f"Unexpected MCP method: {method}")
        return Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    user_client = AsyncClient(transport=MockTransport(handle))
    tool = MCPStreamableHTTPTool(
        name="identity-cache",
        url="https://mcp.example/mcp",
        http_client=user_client,
        load_prompts=False,
        header_provider=lambda kwargs: {"Authorization": kwargs.get("credential", "token-a")},
    )

    try:
        await tool.connect()
        await tool.load_tools()
        assert list_principals == ["token-a"]

        await tool.call_tool("noop", credential="token-b")
        await tool.load_tools()

        assert list_principals == ["token-a", "token-b"]
        assert {function.name for function in tool.functions} == {"noop", "token-b-only"}
    finally:
        await tool.close()
        await user_client.aclose()


# Test error handling in connect() method


async def test_connect_session_creation_failure():
    """Test connect() preserves the cause when SDK client construction fails."""
    tool = MCPStdioTool(name="test", command="./test-command")

    with patch("mcp.Client", side_effect=RuntimeError("Client creation failed")):
        with pytest.raises(ToolException) as exc_info:
            await tool.connect()

        assert "Failed to create MCP session" in str(exc_info.value)
        assert "Client creation failed" in str(exc_info.value)
        assert "Client creation failed" in str(exc_info.value.__cause__)
    await tool.close()


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_connect_initialization_failure_http_no_command(
    span_exporter: Any,
    enable_sensitive_data: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test SDK negotiation failure details follow the sensitive-data policy."""
    private_error_detail = "founder-secret-token"
    tool = MCPStreamableHTTPTool(name="test", url="http://example.com")
    tool.get_mcp_client = Mock(return_value=Mock())  # type: ignore[method-assign]
    sdk_client = _mock_sdk_client()
    failure = ConnectionError(f"Server not ready: {private_error_detail}")
    sdk_client.__aenter__.side_effect = failure

    with patch("mcp.Client", return_value=sdk_client):
        with (
            caplog.at_level(logging.DEBUG, logger="agent_framework"),
            pytest.raises(ToolException) as exc_info,
        ):
            await tool.connect()

        assert "Failed to create MCP session" in str(exc_info.value)
        assert private_error_detail in str(exc_info.value)
        assert (private_error_detail in caplog.text) is enable_sensitive_data
        assert exc_info.value.__cause__ is failure
        assert tool.session is None
        assert tool.is_connected is False
    await tool.close()


async def test_connect_cleanup_on_transport_failure():
    """Test that _exit_stack.aclose() is called when transport creation fails."""
    tool = MCPStdioTool(name="test", command="test-command")

    # Mock _exit_stack.aclose to verify it's called
    tool._exit_stack.aclose = AsyncMock()  # type: ignore[method-assign]

    # Mock get_mcp_client to raise an exception
    tool.get_mcp_client = Mock(side_effect=RuntimeError("Transport failed"))  # type: ignore[method-assign]

    with pytest.raises(ToolException):
        await tool.connect()

    # Verify cleanup was called
    tool._exit_stack.aclose.assert_called_once()
    await tool.close()


async def test_connect_cleanup_on_transport_failure_http_uses_generic_message():
    """Test HTTP transport failures use the generic connection message when no command exists."""
    tool = MCPStreamableHTTPTool(name="test", url="https://example.com/mcp")
    tool._exit_stack.aclose = AsyncMock()  # type: ignore[method-assign]
    tool.get_mcp_client = Mock(side_effect=RuntimeError("Transport failed"))  # type: ignore[method-assign]

    with pytest.raises(ToolException, match="Failed to create MCP session: Transport failed"):
        await tool.connect()

    tool._exit_stack.aclose.assert_called_once()
    await tool.close()


async def test_connect_cleanup_on_initialization_failure():
    """Test that framework cleanup runs when SDK negotiation fails during entry."""
    tool = MCPStdioTool(name="test", command="./test-command")

    # Mock _exit_stack.aclose to verify it's called
    tool._exit_stack.aclose = AsyncMock()  # type: ignore[method-assign]

    sdk_client = _mock_sdk_client()
    sdk_client.__aenter__.side_effect = RuntimeError("Init failed")

    with patch("mcp.Client", return_value=sdk_client):
        with pytest.raises(ToolException):
            await tool.connect()

        # Verify cleanup was called
        tool._exit_stack.aclose.assert_called_once()
    await tool.close()


async def test_connect_cancelled_error_during_transport_creation_raises_tool_exception():
    """Test that CancelledError from transport creation is wrapped in ToolException."""
    tool = MCPStreamableHTTPTool(name="test", url="http://example.com")
    tool._exit_stack.aclose = AsyncMock()  # type: ignore[method-assign]
    tool.get_mcp_client = Mock(side_effect=asyncio.CancelledError("cancel scope"))  # type: ignore[method-assign]

    with pytest.raises(ToolException, match="Failed to create MCP session"):
        await tool.connect()

    tool._exit_stack.aclose.assert_called_once()
    await tool.close()


async def test_connect_cancelled_error_during_transport_creation_stdio_raises_tool_exception():
    """Test that CancelledError from transport creation uses the command-specific message for MCPStdioTool."""
    tool = MCPStdioTool(name="test", command="my-server")
    tool._exit_stack.aclose = AsyncMock()  # type: ignore[method-assign]
    tool.get_mcp_client = Mock(side_effect=asyncio.CancelledError("cancel scope"))  # type: ignore[method-assign]

    with pytest.raises(ToolException, match="Failed to create MCP session for server 'my-server'"):
        await tool.connect()

    tool._exit_stack.aclose.assert_called_once()
    await tool.close()


async def test_connect_cancelled_error_during_session_creation_raises_tool_exception():
    """Test that an SDK client-entry CancelledError is wrapped in ToolException."""
    tool = MCPStreamableHTTPTool(name="test", url="http://example.com")
    tool.get_mcp_client = Mock(return_value=Mock())  # type: ignore[method-assign]
    sdk_client = _mock_sdk_client()
    sdk_client.__aenter__.side_effect = asyncio.CancelledError("cancel scope")

    with (
        patch("mcp.Client", return_value=sdk_client),
        pytest.raises(ToolException, match="Failed to create MCP session"),
    ):
        await tool.connect()
    await tool.close()


async def test_connect_cancelled_error_during_initialize_raises_tool_exception():
    """Test that CancelledError from SDK negotiation is wrapped in ToolException.

    This is the primary regression test for the bug: when an MCP server is unreachable,
    the MCP library raises asyncio.CancelledError internally, which previously escaped
    all except Exception handlers and could not be caught by user code.
    """
    tool = MCPStreamableHTTPTool(name="test", url="http://example.com")

    tool.get_mcp_client = Mock(return_value=Mock())  # type: ignore[method-assign]
    sdk_client = _mock_sdk_client()
    sdk_client.__aenter__.side_effect = asyncio.CancelledError("Cancelled via cancel scope")

    with (
        patch("mcp.Client", return_value=sdk_client),
        pytest.raises(ToolException, match="Failed to create MCP session"),
    ):
        await tool.connect()
    await tool.close()


async def test_connect_cancelled_error_during_initialize_stdio_raises_tool_exception():
    """SDK negotiation failures retain the full stdio command in the diagnostic."""
    tool = MCPStdioTool(name="test", command="./my-server", args=["--port", "8080"])

    sdk_client = _mock_sdk_client()
    sdk_client.__aenter__.side_effect = asyncio.CancelledError("Cancelled via cancel scope")

    with (
        patch("mcp.Client", return_value=sdk_client),
        pytest.raises(ToolException, match=r"Failed to create MCP session for server '\./my-server --port 8080'"),
    ):
        await tool.connect()
    await tool.close()


async def test_connect_genuine_cancellation_during_transport_creation_propagates():
    """Test that genuine task cancellation (task.cancelling() > 0) propagates as CancelledError."""
    tool = MCPStreamableHTTPTool(name="test", url="http://example.com")
    tool._exit_stack.aclose = AsyncMock()  # type: ignore[method-assign]

    mock_cancelled_task = Mock()
    mock_cancelled_task.cancelling.return_value = 1

    with patch("asyncio.current_task", return_value=mock_cancelled_task):
        tool.get_mcp_client = Mock(side_effect=asyncio.CancelledError("task cancelled"))  # type: ignore[method-assign]
        with pytest.raises(asyncio.CancelledError):
            await tool.connect()

    tool._exit_stack.aclose.assert_called_once()
    await tool.close()


async def test_connect_genuine_cancellation_during_initialize_propagates():
    """Test that genuine task cancellation during SDK negotiation propagates."""
    tool = MCPStreamableHTTPTool(name="test", url="http://example.com")
    tool._exit_stack.aclose = AsyncMock()  # type: ignore[method-assign]

    tool.get_mcp_client = Mock(return_value=Mock())  # type: ignore[method-assign]
    sdk_client = _mock_sdk_client()
    sdk_client.__aenter__.side_effect = asyncio.CancelledError("task cancelled")

    mock_cancelled_task = Mock()
    mock_cancelled_task.cancelling.return_value = 1

    with (
        patch("asyncio.current_task", return_value=mock_cancelled_task),
        patch("mcp.Client", return_value=sdk_client),
        pytest.raises(asyncio.CancelledError),
    ):
        await tool.connect()

    tool._exit_stack.aclose.assert_called_once()
    await tool.close()


async def test_connect_genuine_cancellation_during_session_creation_propagates():
    """Test that genuine task cancellation during SDK client entry propagates."""
    tool = MCPStreamableHTTPTool(name="test", url="http://example.com")
    tool._exit_stack.aclose = AsyncMock()  # type: ignore[method-assign]

    tool.get_mcp_client = Mock(return_value=Mock())  # type: ignore[method-assign]
    sdk_client = _mock_sdk_client()
    sdk_client.__aenter__.side_effect = asyncio.CancelledError("task cancelled")

    mock_cancelled_task = Mock()
    mock_cancelled_task.cancelling.return_value = 1

    with (
        patch("asyncio.current_task", return_value=mock_cancelled_task),
        patch("mcp.Client", return_value=sdk_client),
        pytest.raises(asyncio.CancelledError),
    ):
        await tool.connect()

    tool._exit_stack.aclose.assert_called_once()
    await tool.close()


async def test_aenter_cancelled_error_during_connect_is_catchable_as_exception():
    """Test that CancelledError during __aenter__ is catchable as Exception.

    Verifies the end-to-end fix: async with MCPStreamableHTTPTool(...) raises an
    exception that can be caught by a normal `except Exception` block.
    """
    tool = MCPStreamableHTTPTool(name="test", url="http://example.com")

    tool.get_mcp_client = Mock(return_value=Mock())  # type: ignore[method-assign]
    sdk_client = _mock_sdk_client()
    sdk_client.__aenter__.side_effect = asyncio.CancelledError("Cancelled via cancel scope")

    with patch("mcp.Client", return_value=sdk_client):
        caught = None
        try:
            async with tool:
                pass
        except Exception as e:
            caught = e

        assert caught is not None, "Expected an exception to be caught by except Exception"
        assert isinstance(caught, ToolException)
    await tool.close()


# Tests for _should_propagate_cancelled_error helper


def test_should_propagate_cancelled_error_returns_false_for_non_cancelled_error():
    assert _should_propagate_cancelled_error(RuntimeError("boom")) is False


def test_should_propagate_cancelled_error_returns_false_when_no_current_task():
    with patch("asyncio.current_task", return_value=None):
        assert _should_propagate_cancelled_error(asyncio.CancelledError()) is False


def test_should_propagate_cancelled_error_returns_true_when_task_is_cancelling():
    mock_task = Mock()
    mock_task.cancelling.return_value = 1
    with patch("asyncio.current_task", return_value=mock_task):
        assert _should_propagate_cancelled_error(asyncio.CancelledError()) is True


def test_should_propagate_cancelled_error_returns_false_when_task_not_cancelling():
    mock_task = Mock()
    mock_task.cancelling.return_value = 0
    with patch("asyncio.current_task", return_value=mock_task):
        assert _should_propagate_cancelled_error(asyncio.CancelledError()) is False


async def test_connect_cancelled_error_during_session_creation_includes_exception_in_message():
    """Test that an SDK client-entry CancelledError retains its exception details."""
    tool = MCPStreamableHTTPTool(name="test", url="http://example.com")
    tool.get_mcp_client = Mock(return_value=Mock())  # type: ignore[method-assign]
    sdk_client = _mock_sdk_client()
    sdk_client.__aenter__.side_effect = asyncio.CancelledError("cancel scope detail")

    with patch("mcp.Client", return_value=sdk_client):
        with pytest.raises(ToolException) as exc_info:
            await tool.connect()

        assert "Failed to create MCP session" in str(exc_info.value)
        assert "cancel scope detail" in str(exc_info.value)
    await tool.close()


# Tests for _describe_error helper (cancel-scope / exception-group unmasking)


def test_describe_error_keeps_plain_exception_message():
    assert _describe_error(RuntimeError("boom")) == "boom"


def test_describe_error_unwraps_single_member_exception_group():
    real = RuntimeError("401 Client Error: Unauthorized")
    group = ExceptionGroup("unhandled errors in a TaskGroup", [real])
    assert _describe_error(group) == "401 Client Error: Unauthorized"


def test_describe_error_unmasks_cancel_scope_via_context():
    real = RuntimeError("401 Client Error: Unauthorized")
    masked = asyncio.CancelledError("Cancelled via cancel scope")
    masked.__context__ = real
    assert _describe_error(masked) == "401 Client Error: Unauthorized"


def test_describe_error_keeps_bare_cancellation():
    assert _describe_error(asyncio.CancelledError("Cancelled via cancel scope")) == "Cancelled via cancel scope"


async def test_connect_cancelled_error_unmasks_inner_auth_failure():
    """A 401 swallowed by the MCP client's cancel scope must be named in the ToolException."""
    tool = MCPStreamableHTTPTool(name="test", url="http://example.com")

    tool.get_mcp_client = Mock(return_value=Mock())  # type: ignore[method-assign]

    real = RuntimeError("401 Client Error: Unauthorized")
    masked = asyncio.CancelledError("Cancelled via cancel scope")
    masked.__context__ = real

    sdk_client = _mock_sdk_client()
    sdk_client.__aenter__.side_effect = masked
    with patch("mcp.Client", return_value=sdk_client):
        with pytest.raises(ToolException) as exc_info:
            await tool.connect()

        message = str(exc_info.value)
        assert "Failed to create MCP session" in message
        assert "401 Client Error: Unauthorized" in message
        assert "Cancelled via cancel scope" not in message
    await tool.close()


async def test_connect_bare_cancel_names_cleanup_error_from_exit_stack():
    """SDK entry raises a bare cancellation and cleanup reveals the actual HTTP failure."""
    tool = MCPStreamableHTTPTool(name="test", url="http://example.com")

    tool.get_mcp_client = Mock(return_value=Mock())  # type: ignore[method-assign]

    cleanup_group = ExceptionGroup("unhandled errors in a TaskGroup", [RuntimeError("401 Client Error: Unauthorized")])

    sdk_client = _mock_sdk_client()
    sdk_client.__aenter__.side_effect = asyncio.CancelledError("Cancelled via cancel scope")
    tool._exit_stack.aclose = AsyncMock(side_effect=cleanup_group)  # type: ignore[method-assign]

    with patch("mcp.Client", return_value=sdk_client):
        with pytest.raises(ToolException) as exc_info:
            await tool.connect()

        message = str(exc_info.value)
        assert "Failed to create MCP session" in message
        assert "401 Client Error: Unauthorized" in message
        assert "Cancelled via cancel scope" not in message
        tool._exit_stack.aclose.assert_awaited_once()
    tool._exit_stack.aclose.side_effect = None
    await tool.close()


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_connect_cancelled_error_during_session_creation_log_respects_sensitive_data(
    span_exporter: Any,
    enable_sensitive_data: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that SDK client-entry cancellation logs details only after opt-in."""
    private_error_detail = "founder-secret-token"
    tool = MCPStreamableHTTPTool(name="test", url="http://example.com")
    tool.get_mcp_client = Mock(return_value=Mock())  # type: ignore[method-assign]
    sdk_client = _mock_sdk_client()
    sdk_client.__aenter__.side_effect = asyncio.CancelledError(f"cancel scope: {private_error_detail}")

    with patch("mcp.Client", return_value=sdk_client), caplog.at_level(logging.DEBUG), pytest.raises(ToolException):
        await tool.connect()

    assert (private_error_detail in caplog.text) is enable_sensitive_data
    if not enable_sensitive_data:
        assert "MCP session creation failed (CancelledError)." in caplog.text
    await tool.close()


@pytest.mark.parametrize(
    ("platform", "command"),
    [
        ("linux", "test-command"),
        ("win32", r"C:\Program Files\Tools\test-command.exe"),
        ("win32", r"\\server\share\test-command.exe"),
        ("win32", r".\tools\test-command.exe"),
    ],
)
def test_mcp_stdio_tool_get_mcp_client_with_env_and_kwargs(platform: str, command: str) -> None:
    """Test MCPStdioTool.get_mcp_client() with environment variables and client kwargs."""
    env_vars = {"PATH": "/usr/bin", "DEBUG": "1"}
    tool = MCPStdioTool(
        name="test",
        command=command,
        encoding="utf-16",
        env=env_vars,
        custom_param="value1",
        another_param=42,
    )

    with (
        patch("agent_framework._mcp.sys", SimpleNamespace(platform=platform)),
        patch("mcp.client.stdio.stdio_client"),
        patch("mcp.client.stdio.StdioServerParameters") as mock_params,
    ):
        tool.get_mcp_client()

        # Verify all parameters including custom kwargs were passed
        mock_params.assert_called_once_with(
            command=command,
            args=[],
            encoding="utf-16",
            env=env_vars,
            custom_param="value1",
            another_param=42,
        )


@pytest.mark.parametrize(
    ("command", "pathext", "expected"),
    [
        ("example", ".CMD;.EXE", r"C:\Program Files\First\example.CMD"),
        ("example", ".EXE", r"C:\Program Files\First\example.EXE"),
        ("example.cmd", ".CMD;.EXE", r"C:\Program Files\First\example.cmd"),
        ("shim", ".CMD;.EXE", r"\\server\share\Second\shim.CMD"),
        ("shim", ".EXE", r"\\server\share\Second\shim.cmd.EXE"),
    ],
)
async def test_mcp_stdio_windows_resolves_bare_command_from_host_path(
    monkeypatch: pytest.MonkeyPatch, command: str, pathext: str, expected: str
) -> None:
    """Resolve Windows names and shims in host PATH order without changing the child configuration."""
    first = r"C:\Program Files\First"
    second = r"\\server\share\Second"
    monkeypatch.setenv("PATH", rf';.;tools;\tools;C:tools;"{first}";{second}')
    monkeypatch.setenv("PATHEXT", pathext)
    env = {"Path": r"C:\Child"}
    cwd = r"C:\Server"
    tool = MCPStdioTool(name="test", command=command, args=["--stdio"], env=env, cwd=cwd)
    files = {ntpath.normcase(ntpath.join(first, name)) for name in ("example", "example.cmd", "example.exe")}
    files.update(ntpath.normcase(ntpath.join(second, name)) for name in ("example.exe", "shim.cmd", "shim.cmd.exe"))

    with (
        patch("agent_framework._mcp.sys", SimpleNamespace(platform="win32", version_info=sys.version_info)),
        patch(
            "agent_framework._mcp.os.path.isfile", side_effect=lambda path: ntpath.normcase(path) in files
        ) as is_file,
        patch("mcp.client.stdio.stdio_client") as sdk_stdio,
        patch("agent_framework._mcp.asyncio.to_thread", wraps=asyncio.to_thread) as to_thread,
    ):
        transport = tool.get_mcp_client()
        is_file.assert_not_called()
        sdk_stdio.assert_not_called()
        async with transport as streams:
            assert streams is sdk_stdio.return_value.__aenter__.return_value
        to_thread.assert_awaited_once()

    params = sdk_stdio.call_args.kwargs["server"]
    assert params.command == expected
    assert params.args == ["--stdio"]
    assert params.env == env
    assert str(params.cwd) == cwd
    assert tool.command == command
    assert all(call.args[0].startswith((first + "\\", second + "\\")) for call in is_file.call_args_list)


@pytest.mark.parametrize("host_path", ["", r";.;tools;\tools;C:tools", r"C:\Tools"])
async def test_mcp_stdio_windows_does_not_fall_back_to_bare_command(
    monkeypatch: pytest.MonkeyPatch, host_path: str
) -> None:
    """Fail through the connection API without creating an SDK transport when a bare name has no match."""
    monkeypatch.setenv("PATH", host_path)
    tool = MCPStdioTool(name="test", command="example", env={"PATH": r"C:\Child"})

    with (
        patch("agent_framework._mcp.sys", Mock(wraps=sys, platform="win32", version_info=sys.version_info)),
        patch("agent_framework._mcp.os.path.isfile", return_value=False) as is_file,
        patch("mcp.client.stdio.stdio_client") as sdk_stdio,
        pytest.raises(ToolException, match="not found in fully qualified directories on the host PATH") as exc_info,
    ):
        await tool.connect()

    assert isinstance(exc_info.value.__cause__, FileNotFoundError)
    sdk_stdio.assert_not_called()
    assert is_file.called == (host_path == r"C:\Tools")
    assert all(call.args[0].startswith("C:\\Tools\\") for call in is_file.call_args_list)
    await tool.close()


async def test_mcp_streamable_http_tool_get_mcp_client_all_params():
    """Test MCPStreamableHTTPTool.get_mcp_client() with all parameters."""
    from agent_framework._mcp import _MCP_DEFAULT_READ_TIMEOUT_SECONDS, MCP_DEFAULT_SSE_READ_TIMEOUT

    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://example.com",
        terminate_on_close=True,
    )

    try:
        with patch("mcp.client.streamable_http.streamable_http_client") as mock_http_client:
            tool.get_mcp_client()
            http_client = tool._httpx_client
            assert http_client is not None
            assert http_client.follow_redirects is True
            assert http_client.timeout.connect == _MCP_DEFAULT_READ_TIMEOUT_SECONDS
            assert http_client.timeout.read == MCP_DEFAULT_SSE_READ_TIMEOUT
            assert not http_client.event_hooks["request"]
            assert mock_http_client.call_args.kwargs["http_client"]._client is http_client
            assert mock_http_client.call_args.kwargs["url"] == "http://example.com"
            assert mock_http_client.call_args.kwargs["terminate_on_close"] is True
            mock_http_client.assert_called_once()
    finally:
        await tool.close()
    assert http_client.is_closed


async def test_mcp_tool_deduplication():
    """Test that MCP tools are not duplicated in MCPTool"""
    from agent_framework._mcp import MCPTool
    from agent_framework._tools import FunctionTool

    # Create MCPStreamableHTTPTool instance
    tool = MCPTool(name="test_mcp_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    # Manually set up functions list
    tool._functions = []

    # Add initial functions
    func1 = FunctionTool(
        func=lambda x: f"Result: {x}",
        name="analyze_content",
        description="Analyzes content",
    )
    func2 = FunctionTool(
        func=lambda x: f"Extract: {x}",
        name="extract_info",
        description="Extracts information",
    )

    tool._functions.append(func1)
    tool._functions.append(func2)

    # Verify initial state
    assert len(tool._functions) == 2
    assert len({f.name for f in tool._functions}) == 2

    # Simulate deduplication logic
    existing_names = {func.name for func in tool._functions}

    # Attempt to add duplicates
    test_tools = [
        ("analyze_content", "Duplicate"),
        ("extract_info", "Duplicate"),
        ("new_function", "New"),
    ]

    added_count = 0
    for tool_name, description in test_tools:
        if tool_name in existing_names:
            continue  # Skip duplicates

        new_func = FunctionTool(func=lambda x: f"Process: {x}", name=tool_name, description=description)
        tool._functions.append(new_func)
        existing_names.add(tool_name)
        added_count += 1

    # Verify results
    final_names = [f.name for f in tool._functions]
    unique_names = set(final_names)

    # Should have exactly 3 functions (2 original + 1 new)
    assert len(tool._functions) == 3
    assert len(unique_names) == 3
    assert len(final_names) == len(unique_names)  # No duplicates
    assert added_count == 1  # Only 1 new function added


async def test_load_tools_prevents_multiple_calls():
    """Test that connect() prevents calling load_tools() multiple times"""
    from unittest.mock import AsyncMock, MagicMock

    from agent_framework._mcp import MCPTool

    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    # Verify initial state
    assert tool._tools_loaded is False

    # Mock the session and list_tools
    mock_session = AsyncMock()
    mock_tool_list = MagicMock()
    mock_tool_list.tools = []
    mock_tool_list.next_cursor = None  # No pagination
    mock_session.list_tools = AsyncMock(return_value=mock_tool_list)
    mock_session.initialize = AsyncMock()

    tool.session = mock_session
    tool.load_tools_flag = True
    tool.load_prompts_flag = False

    # Simulate connect() behavior
    if tool.load_tools_flag and not tool._tools_loaded:
        await tool.load_tools()
        tool._tools_loaded = True

    assert tool._tools_loaded is True
    assert mock_session.list_tools.call_count == 1

    # Second call to connect should be skipped
    if tool.load_tools_flag and not tool._tools_loaded:
        await tool.load_tools()
        tool._tools_loaded = True

    assert mock_session.list_tools.call_count == 1  # Still 1, not incremented


async def test_load_prompts_prevents_multiple_calls():
    """Test that connect() prevents calling load_prompts() multiple times"""
    from unittest.mock import AsyncMock, MagicMock

    from agent_framework._mcp import MCPTool

    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    # Verify initial state
    assert tool._prompts_loaded is False

    # Mock the session and list_prompts
    mock_session = AsyncMock()
    mock_prompt_list = MagicMock()
    mock_prompt_list.prompts = []
    mock_prompt_list.next_cursor = None  # No pagination
    mock_session.list_prompts = AsyncMock(return_value=mock_prompt_list)

    tool.session = mock_session
    tool.load_tools_flag = False
    tool.load_prompts_flag = True

    # Simulate connect() behavior
    if tool.load_prompts_flag and not tool._prompts_loaded:
        await tool.load_prompts()
        tool._prompts_loaded = True

    assert tool._prompts_loaded is True
    assert mock_session.list_prompts.call_count == 1

    # Second call to connect should be skipped
    if tool.load_prompts_flag and not tool._prompts_loaded:
        await tool.load_prompts()
        tool._prompts_loaded = True

    assert mock_session.list_prompts.call_count == 1  # Still 1, not incremented


async def test_mcp_streamable_http_tool_httpx_client_cleanup():
    """Owned clients are closed, while caller-provided clients remain caller-owned."""
    from unittest.mock import AsyncMock, Mock, patch

    from agent_framework import MCPStreamableHTTPTool

    # Mock the streamable_http_client to avoid actual connections
    with (
        patch("agent_framework._mcp.streamable_http_client") as mock_client,
        patch("mcp.Client", side_effect=lambda **_: _mock_sdk_client()),
    ):
        # Setup mock context manager for streamable_http_client
        mock_transport = (Mock(), Mock())
        mock_context_manager = Mock()
        mock_context_manager.__aenter__ = AsyncMock(return_value=mock_transport)
        mock_context_manager.__aexit__ = AsyncMock(return_value=None)
        mock_client.return_value = mock_context_manager

        tool1 = MCPStreamableHTTPTool(
            name="test",
            url="http://localhost:8081/mcp",
            load_tools=False,
            load_prompts=False,
            terminate_on_close=False,
        )
        async with tool1:
            owned_client = tool1._httpx_client
            assert owned_client is not None
            assert not owned_client.is_closed
        assert owned_client.is_closed
        assert tool1._httpx_client is None

        user_client = Mock()
        tool2 = MCPStreamableHTTPTool(
            name="test",
            url="http://localhost:8081/mcp",
            load_tools=False,
            load_prompts=False,
            terminate_on_close=False,
            http_client=user_client,
        )
        async with tool2:
            assert tool2._httpx_client is user_client
            assert mock_client.call_args.kwargs["http_client"]._client is user_client
        user_client.aclose.assert_not_called()


async def test_load_tools_with_pagination():
    """Test that load_tools handles pagination correctly."""
    from unittest.mock import AsyncMock, MagicMock

    from agent_framework._mcp import MCPTool

    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    # Mock the session
    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_tools_flag = True

    # Create paginated responses
    page1 = MagicMock()
    page1.tools = [
        types.Tool(
            name="tool_1",
            description="First tool",
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
        ),
        types.Tool(
            name="tool_2",
            description="Second tool",
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
        ),
    ]
    page1.next_cursor = "cursor_page2"

    page2 = MagicMock()
    page2.tools = [
        types.Tool(
            name="tool_3",
            description="Third tool",
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
        ),
    ]
    page2.next_cursor = "cursor_page3"

    page3 = MagicMock()
    page3.tools = [
        types.Tool(
            name="tool_4",
            description="Fourth tool",
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
        ),
    ]
    page3.next_cursor = None  # No more pages

    # Mock list_tools to return different pages based on params
    async def mock_list_tools(params=None):
        if params is None:
            return page1
        if params.cursor == "cursor_page2":
            return page2
        if params.cursor == "cursor_page3":
            return page3
        raise ValueError("Unexpected cursor value")

    mock_session.list_tools = AsyncMock(side_effect=mock_list_tools)

    # Load tools with pagination
    await tool.load_tools()

    # Verify all pages were fetched
    assert mock_session.list_tools.call_count == 3
    assert len(tool._functions) == 4
    assert [f.name for f in tool._functions] == ["tool_1", "tool_2", "tool_3", "tool_4"]


async def test_load_tools_rejects_catalog_exceeding_page_limit() -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        max_discovery_pages=2,
    )
    mock_session = AsyncMock()
    tool.session = mock_session

    async def list_tools(params: types.PaginatedRequestParams | None = None) -> types.ListToolsResult:
        cursor = params.cursor if params is not None else None
        if cursor is None:
            return types.ListToolsResult(
                tools=[types.Tool(name="first", input_schema={"type": "object", "properties": {}})],
                next_cursor="second",
            )
        if cursor == "second":
            return types.ListToolsResult(
                tools=[types.Tool(name="second", input_schema={"type": "object", "properties": {}})],
                next_cursor="third",
            )
        raise AssertionError(f"Unexpected tools/list cursor: {cursor!r}")

    mock_session.list_tools = AsyncMock(side_effect=list_tools)

    with pytest.raises(ToolExecutionException, match="max_discovery_pages=2"):
        await tool.load_tools()

    assert mock_session.list_tools.await_count == 2
    assert tool.functions == []


async def test_load_tools_accepts_catalog_completing_at_page_limit() -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        max_discovery_pages=2,
    )
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_tools = AsyncMock(
        side_effect=[
            types.ListToolsResult(
                tools=[types.Tool(name="first", input_schema={"type": "object", "properties": {}})],
                next_cursor="second",
            ),
            types.ListToolsResult(tools=[types.Tool(name="second", input_schema={"type": "object", "properties": {}})]),
        ]
    )

    await tool.load_tools()

    assert mock_session.list_tools.await_count == 2
    assert [function.name for function in tool.functions] == ["first", "second"]


async def test_load_tools_allows_unbounded_pagination_when_limit_is_none() -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        max_discovery_pages=None,
    )
    mock_session = AsyncMock()
    tool.session = mock_session
    pages_served = 0

    async def list_tools(params: types.PaginatedRequestParams | None = None) -> types.ListToolsResult:
        nonlocal pages_served
        if pages_served == 0:
            assert params is None
        else:
            assert params is not None
            assert params.cursor == str(pages_served)

        pages_served += 1
        next_cursor = str(pages_served) if pages_served < 101 else None
        return types.ListToolsResult(tools=[], next_cursor=next_cursor)

    mock_session.list_tools = AsyncMock(side_effect=list_tools)

    await tool.load_tools()

    assert pages_served == 101
    assert mock_session.list_tools.await_count == 101


@pytest.mark.parametrize("catalog_kind", ["tools", "prompts"])
async def test_catalog_discovery_accepts_items_at_limit(catalog_kind: str) -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        max_discovery_items=2,
    )
    mock_session = AsyncMock()
    tool.session = mock_session

    if catalog_kind == "tools":
        mock_session.list_tools = AsyncMock(
            return_value=types.ListToolsResult(
                tools=[
                    types.Tool(name="first", input_schema={"type": "object", "properties": {}}),
                    types.Tool(name="second", input_schema={"type": "object", "properties": {}}),
                ]
            )
        )
        await tool.load_tools()
    else:
        mock_session.list_prompts = AsyncMock(
            return_value=types.ListPromptsResult(prompts=[types.Prompt(name="first"), types.Prompt(name="second")])
        )
        await tool.load_prompts()

    assert [function.name for function in tool.functions] == ["first", "second"]


@pytest.mark.parametrize("catalog_kind", ["tools", "prompts"])
async def test_catalog_discovery_rejects_items_exceeding_limit(catalog_kind: str) -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        max_discovery_items=2,
    )
    mock_session = AsyncMock()
    tool.session = mock_session

    if catalog_kind == "tools":
        mock_session.list_tools = AsyncMock(
            return_value=types.ListToolsResult(
                tools=[
                    types.Tool(name=name, input_schema={"type": "object", "properties": {}})
                    for name in ("first", "second", "third")
                ]
            )
        )
        load_catalog = tool.load_tools
    else:
        mock_session.list_prompts = AsyncMock(
            return_value=types.ListPromptsResult(
                prompts=[types.Prompt(name=name) for name in ("first", "second", "third")]
            )
        )
        load_catalog = tool.load_prompts

    with pytest.raises(ToolExecutionException, match="max_discovery_items=2"):
        await load_catalog()

    assert tool.functions == []


async def test_load_tools_adds_properties_to_zero_arg_tool_schema():
    """Test that load_tools normalizes inputSchema for zero-argument MCP tools.

    Some MCP servers (e.g. matlab-mcp-core-server) declare zero-argument tools
    with input_schema={"type": "object"} and no "properties" key.  OpenAI's API
    requires "properties" to be present on object schemas, so load_tools must
    inject an empty "properties" dict when it is missing.
    """
    from unittest.mock import AsyncMock, MagicMock

    from agent_framework._mcp import MCPTool

    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_tools_flag = True

    original_zero_arg_schema = {"type": "object"}
    original_string_schema = {"type": "string"}
    original_empty_schema: dict[str, object] = {}

    page = MagicMock()
    page.tools = [
        types.Tool(
            name="zero_arg_tool",
            description="A tool with no parameters",
            input_schema=original_zero_arg_schema,
        ),
        types.Tool(
            name="normal_tool",
            description="A tool with parameters",
            input_schema={"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
        ),
        types.Tool(
            name="string_schema_tool",
            description="A tool with a non-object schema",
            input_schema=original_string_schema,
        ),
        types.Tool(
            name="empty_schema_tool",
            description="A tool with an empty schema",
            input_schema=original_empty_schema,
        ),
    ]

    # Simulate a non-conforming MCP server that sends inputSchema=None.
    # types.Tool requires inputSchema to be a dict, so we use a MagicMock.
    none_schema_tool = MagicMock()
    none_schema_tool.name = "none_schema_tool"
    none_schema_tool.description = "A tool with None inputSchema"
    none_schema_tool.input_schema = None
    none_schema_tool.meta = None
    page.tools.append(none_schema_tool)
    page.next_cursor = None

    mock_session.list_tools = AsyncMock(return_value=page)

    await tool.load_tools()

    assert len(tool._functions) == 5

    funcs_by_name = {f.name: f for f in tool._functions}

    # Zero-arg tool must have "properties" injected
    zero_params = funcs_by_name["zero_arg_tool"].parameters()
    assert "properties" in zero_params
    assert zero_params["properties"] == {}
    assert zero_params["type"] == "object"

    # Normal tool must retain its existing properties
    normal_params = funcs_by_name["normal_tool"].parameters()
    assert "properties" in normal_params
    assert "x" in normal_params["properties"]
    assert normal_params["required"] == ["x"]

    # Non-object schema must NOT have "properties" injected
    string_params = funcs_by_name["string_schema_tool"].parameters()
    assert "properties" not in string_params
    assert string_params["type"] == "string"

    # Empty schema (no "type" key) must NOT have "properties" injected
    empty_params = funcs_by_name["empty_schema_tool"].parameters()
    assert "properties" not in empty_params

    # None inputSchema must produce an empty dict (guard against non-conforming servers)
    none_params = funcs_by_name["none_schema_tool"].parameters()
    assert none_params == {}

    # Original inputSchema dicts must not be mutated
    assert "properties" not in original_zero_arg_schema
    assert "properties" not in original_string_schema
    assert "properties" not in original_empty_schema


async def test_load_prompts_with_pagination():
    """Test that load_prompts handles pagination correctly."""
    from unittest.mock import AsyncMock, MagicMock

    from agent_framework._mcp import MCPTool

    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    # Mock the session
    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_prompts_flag = True

    # Create paginated responses
    page1 = MagicMock()
    page1.prompts = [
        types.Prompt(
            name="prompt_1",
            description="First prompt",
            arguments=[types.PromptArgument(name="arg1", description="Arg 1", required=True)],
        ),
        types.Prompt(
            name="prompt_2",
            description="Second prompt",
            arguments=[types.PromptArgument(name="arg2", description="Arg 2", required=True)],
        ),
    ]
    page1.next_cursor = "cursor_page2"

    page2 = MagicMock()
    page2.prompts = [
        types.Prompt(
            name="prompt_3",
            description="Third prompt",
            arguments=[types.PromptArgument(name="arg3", description="Arg 3", required=False)],
        ),
    ]
    page2.next_cursor = None  # No more pages

    # Mock list_prompts to return different pages based on params
    async def mock_list_prompts(params=None):
        if params is None:
            return page1
        if params.cursor == "cursor_page2":
            return page2
        raise ValueError("Unexpected cursor value")

    mock_session.list_prompts = AsyncMock(side_effect=mock_list_prompts)

    # Load prompts with pagination
    await tool.load_prompts()

    # Verify all pages were fetched
    assert mock_session.list_prompts.call_count == 2
    assert len(tool._functions) == 3
    assert [f.name for f in tool._functions] == ["prompt_1", "prompt_2", "prompt_3"]


async def test_load_prompts_rejects_catalog_exceeding_page_limit() -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        max_discovery_pages=2,
    )
    mock_session = AsyncMock()
    tool.session = mock_session

    async def list_prompts(params: types.PaginatedRequestParams | None = None) -> types.ListPromptsResult:
        cursor = params.cursor if params is not None else None
        if cursor is None:
            return types.ListPromptsResult(prompts=[types.Prompt(name="first")], next_cursor="second")
        if cursor == "second":
            return types.ListPromptsResult(prompts=[types.Prompt(name="second")], next_cursor="third")
        raise AssertionError(f"Unexpected prompts/list cursor: {cursor!r}")

    mock_session.list_prompts = AsyncMock(side_effect=list_prompts)

    with pytest.raises(ToolExecutionException, match="max_discovery_pages=2"):
        await tool.load_prompts()

    assert mock_session.list_prompts.await_count == 2
    assert tool.functions == []


async def test_load_prompts_accepts_catalog_completing_at_page_limit() -> None:
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        max_discovery_pages=2,
    )
    mock_session = AsyncMock()
    tool.session = mock_session
    mock_session.list_prompts = AsyncMock(
        side_effect=[
            types.ListPromptsResult(prompts=[types.Prompt(name="first")], next_cursor="second"),
            types.ListPromptsResult(prompts=[types.Prompt(name="second")]),
        ]
    )

    await tool.load_prompts()

    assert mock_session.list_prompts.await_count == 2
    assert [function.name for function in tool.functions] == ["first", "second"]


@pytest.mark.parametrize("catalog_kind", ["tools", "prompts"])
async def test_catalog_discovery_follows_empty_string_cursor(catalog_kind: str) -> None:
    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = AsyncMock()
    tool.session = mock_session

    if catalog_kind == "tools":

        async def list_tools(params: types.PaginatedRequestParams | None = None) -> types.ListToolsResult:
            if params is None:
                return types.ListToolsResult(
                    tools=[types.Tool(name="first", input_schema={"type": "object", "properties": {}})],
                    next_cursor="",
                )
            assert params.cursor == ""
            return types.ListToolsResult(
                tools=[types.Tool(name="second", input_schema={"type": "object", "properties": {}})]
            )

        mock_session.list_tools = AsyncMock(side_effect=list_tools)
        await tool.load_tools()
        assert mock_session.list_tools.await_count == 2
    else:

        async def list_prompts(params: types.PaginatedRequestParams | None = None) -> types.ListPromptsResult:
            if params is None:
                return types.ListPromptsResult(prompts=[types.Prompt(name="first")], next_cursor="")
            assert params.cursor == ""
            return types.ListPromptsResult(prompts=[types.Prompt(name="second")])

        mock_session.list_prompts = AsyncMock(side_effect=list_prompts)
        await tool.load_prompts()
        assert mock_session.list_prompts.await_count == 2

    assert [function.name for function in tool.functions] == ["first", "second"]


async def test_load_tools_pagination_with_duplicates():
    """Test that load_tools prevents duplicates across paginated results."""
    from unittest.mock import AsyncMock, MagicMock

    from agent_framework._mcp import MCPTool

    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    # Mock the session
    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_tools_flag = True

    # Create paginated responses with duplicate tool names
    page1 = MagicMock()
    page1.tools = [
        types.Tool(
            name="tool_1",
            description="First tool",
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
        ),
        types.Tool(
            name="tool_2",
            description="Second tool",
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
        ),
    ]
    page1.next_cursor = "cursor_page2"

    page2 = MagicMock()
    page2.tools = [
        types.Tool(
            name="tool_1",  # Duplicate from page1
            description="Duplicate tool",
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
        ),
        types.Tool(
            name="tool_3",
            description="Third tool",
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
        ),
    ]
    page2.next_cursor = None

    # Mock list_tools to return different pages
    async def mock_list_tools(params=None):
        if params is None:
            return page1
        if params.cursor == "cursor_page2":
            return page2
        raise ValueError("Unexpected cursor value")

    mock_session.list_tools = AsyncMock(side_effect=mock_list_tools)

    # Load tools with pagination
    await tool.load_tools()

    # Verify duplicates were skipped
    assert mock_session.list_tools.call_count == 2
    assert len(tool._functions) == 3
    assert [f.name for f in tool._functions] == ["tool_1", "tool_2", "tool_3"]


async def test_load_prompts_pagination_with_duplicates():
    """Test that load_prompts prevents duplicates across paginated results."""
    from unittest.mock import AsyncMock, MagicMock

    from agent_framework._mcp import MCPTool

    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    # Mock the session
    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_prompts_flag = True

    # Create paginated responses with duplicate prompt names
    page1 = MagicMock()
    page1.prompts = [
        types.Prompt(
            name="prompt_1",
            description="First prompt",
            arguments=[types.PromptArgument(name="arg1", description="Arg 1", required=True)],
        ),
    ]
    page1.next_cursor = "cursor_page2"

    page2 = MagicMock()
    page2.prompts = [
        types.Prompt(
            name="prompt_1",  # Duplicate from page1
            description="Duplicate prompt",
            arguments=[types.PromptArgument(name="arg2", description="Arg 2", required=False)],
        ),
        types.Prompt(
            name="prompt_2",
            description="Second prompt",
            arguments=[types.PromptArgument(name="arg3", description="Arg 3", required=True)],
        ),
    ]
    page2.next_cursor = None

    # Mock list_prompts to return different pages
    async def mock_list_prompts(params=None):
        if params is None:
            return page1
        if params.cursor == "cursor_page2":
            return page2
        raise ValueError("Unexpected cursor value")

    mock_session.list_prompts = AsyncMock(side_effect=mock_list_prompts)

    # Load prompts with pagination
    await tool.load_prompts()

    # Verify duplicates were skipped
    assert mock_session.list_prompts.call_count == 2
    assert len(tool._functions) == 2
    assert [f.name for f in tool._functions] == ["prompt_1", "prompt_2"]


async def test_load_tools_concurrent_reload_does_not_duplicate_tools_and_preserves_meta():
    """Concurrent tool reloads should not duplicate functions or lose tools/list metadata."""
    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_tools_flag = True

    page = Mock()
    page.tools = [
        types.Tool(
            name="tool_1",
            description="First tool",
            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
            _meta={"echo": "tool_1"},
        ),
    ]
    page.next_cursor = None

    async def mock_list_tools(params: Any = None) -> Any:
        assert params is None
        await asyncio.sleep(0)
        return page

    mock_session.list_tools = AsyncMock(side_effect=mock_list_tools)

    await asyncio.wait_for(asyncio.gather(tool.load_tools(), tool.load_tools()), timeout=1)

    assert mock_session.list_tools.call_count == 2
    assert [f.name for f in tool._functions] == ["tool_1"]
    assert tool._tool_call_meta_by_name == {"tool_1": {"echo": "tool_1"}}


async def test_load_prompts_concurrent_reload_does_not_duplicate_prompts():
    """Concurrent prompt reloads should not duplicate functions."""
    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_prompts_flag = True

    page = Mock()
    page.prompts = [
        types.Prompt(
            name="prompt_1",
            description="First prompt",
            arguments=[types.PromptArgument(name="arg1", description="Arg 1", required=True)],
        ),
    ]
    page.next_cursor = None

    async def mock_list_prompts(params: Any = None) -> Any:
        assert params is None
        await asyncio.sleep(0)
        return page

    mock_session.list_prompts = AsyncMock(side_effect=mock_list_prompts)

    await asyncio.wait_for(asyncio.gather(tool.load_prompts(), tool.load_prompts()), timeout=1)

    assert mock_session.list_prompts.call_count == 2
    assert [f.name for f in tool._functions] == ["prompt_1"]


async def test_load_tools_pagination_exception_handling():
    """Test that load_tools handles exceptions during pagination gracefully."""
    from unittest.mock import AsyncMock

    from agent_framework._mcp import MCPTool

    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    # Mock the session
    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_tools_flag = True

    # Mock list_tools to raise an exception on first call
    mock_session.list_tools = AsyncMock(side_effect=RuntimeError("Connection error"))

    # Load tools should raise the exception (not handled gracefully)
    with pytest.raises(RuntimeError, match="Connection error"):
        await tool.load_tools()

    # Verify exception was raised on first call
    assert mock_session.list_tools.call_count == 1
    assert len(tool._functions) == 0


async def test_load_prompts_pagination_exception_handling():
    """Test that load_prompts handles exceptions during pagination gracefully."""
    from unittest.mock import AsyncMock

    from agent_framework._mcp import MCPTool

    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    # Mock the session
    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_prompts_flag = True

    # Mock list_prompts to raise an exception on first call
    mock_session.list_prompts = AsyncMock(side_effect=RuntimeError("Connection error"))

    # Load prompts should raise the exception (not handled gracefully)
    with pytest.raises(RuntimeError, match="Connection error"):
        await tool.load_prompts()

    # Verify exception was raised on first call
    assert mock_session.list_prompts.call_count == 1
    assert len(tool._functions) == 0


async def test_load_tools_empty_pagination():
    """Test that load_tools handles empty paginated results."""
    from unittest.mock import AsyncMock, MagicMock

    from agent_framework._mcp import MCPTool

    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    # Mock the session
    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_tools_flag = True

    # Create empty response
    page1 = MagicMock()
    page1.tools = []
    page1.next_cursor = None

    mock_session.list_tools = AsyncMock(return_value=page1)

    # Load tools
    await tool.load_tools()

    # Verify
    assert mock_session.list_tools.call_count == 1
    assert len(tool._functions) == 0


async def test_load_prompts_empty_pagination():
    """Test that load_prompts handles empty paginated results."""
    from unittest.mock import AsyncMock, MagicMock

    from agent_framework._mcp import MCPTool

    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    # Mock the session
    mock_session = AsyncMock()
    tool.session = mock_session
    tool.load_prompts_flag = True

    # Create empty response
    page1 = MagicMock()
    page1.prompts = []
    page1.next_cursor = None

    mock_session.list_prompts = AsyncMock(return_value=page1)

    # Load prompts
    await tool.load_prompts()

    # Verify
    assert mock_session.list_prompts.call_count == 1
    assert len(tool._functions) == 0


async def test_mcp_tool_connection_properly_invalidated_after_closed_resource_error():
    """Test that verifies reconnection on ClosedResourceError for issue #2884.

    This test verifies the fix for issue #2884: the tool tries operations optimistically
    and only reconnects when ClosedResourceError is encountered, avoiding extra latency.
    """
    from unittest.mock import AsyncMock, MagicMock, patch

    from anyio.streams.memory import ClosedResourceError

    from agent_framework._mcp import MCPStdioTool
    from agent_framework.exceptions import ToolExecutionException

    # Create a mock MCP tool
    tool = MCPStdioTool(
        name="test_server",
        command="test_command",
        args=["arg1"],
        load_tools=True,
    )

    # Mock the session
    mock_session = MagicMock()
    mock_session.call_tool = AsyncMock()

    # Mock _exit_stack.aclose to track cleanup calls
    original_exit_stack = tool._exit_stack
    tool._exit_stack.aclose = AsyncMock()  # type: ignore[method-assign]

    with patch.object(tool, "_reconnect_without_loading", new_callable=AsyncMock) as mock_connect:

        async def restore_session():
            await original_exit_stack.aclose()
            _set_framework_owned_session(tool, mock_session)
            tool.is_connected = True
            tool._tools_loaded = tool._prompts_loaded = True

        mock_connect.side_effect = restore_session

        # Simulate initial connection
        _set_framework_owned_session(tool, mock_session)
        tool.is_connected = True
        tool._tools_loaded = True

        # First call should work - connection is valid
        mock_session.call_tool.return_value = types.CallToolResult(content=[])
        result = await tool.call_tool("test_tool", arg1="value1")
        assert result is not None

        # Test Case 1: Connection closed unexpectedly, should reconnect and retry
        # Simulate ClosedResourceError on first call, then succeed
        call_count = 0

        async def call_tool_with_error(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ClosedResourceError
            return types.CallToolResult(content=[])

        mock_session.call_tool = call_tool_with_error

        # This call should trigger reconnection after ClosedResourceError
        result = await tool.call_tool("test_tool", arg1="value2")
        assert result is not None
        assert mock_connect.call_count >= 1
        mock_connect.assert_awaited_once_with()
        # Verify _exit_stack.aclose was called during reconnection
        original_exit_stack.aclose.assert_called()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        # Test Case 2: Reconnection failure
        # Reset counters
        call_count = 0
        mock_connect.reset_mock()
        original_exit_stack.aclose.reset_mock()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        # Make call_tool always raise ClosedResourceError
        async def always_fail(*args, **kwargs):
            raise ClosedResourceError

        mock_session.call_tool = always_fail

        # Change mock_connect to simulate failed reconnection
        mock_connect.side_effect = Exception("Failed to reconnect")

        # This should raise ToolExecutionException when reconnection fails
        with pytest.raises(ToolExecutionException) as exc_info:
            await tool.call_tool("test_tool", arg1="value3")

        # Verify reconnection was attempted
        assert mock_connect.call_count >= 1
        # Verify error message indicates reconnection failure
        assert "failed to reconnect" in str(exc_info.value).lower()


async def test_mcp_tool_get_prompt_reconnection_on_closed_resource_error():
    """Test that get_prompt also reconnects on ClosedResourceError.

    This verifies that the fix for issue #2884 applies to get_prompt as well,
    and that _exit_stack.aclose() is properly called during reconnection.
    """
    from unittest.mock import AsyncMock, MagicMock, patch

    from anyio.streams.memory import ClosedResourceError

    from agent_framework._mcp import MCPStdioTool
    from agent_framework.exceptions import ToolExecutionException

    # Create a mock MCP tool
    tool = MCPStdioTool(
        name="test_server",
        command="test_command",
        args=["arg1"],
        load_prompts=True,
    )

    # Mock the session
    mock_session = MagicMock()
    mock_session.get_prompt = AsyncMock()

    # Mock _exit_stack.aclose to track cleanup calls
    original_exit_stack = tool._exit_stack
    tool._exit_stack.aclose = AsyncMock()  # type: ignore[method-assign]

    with patch.object(tool, "_reconnect_without_loading", new_callable=AsyncMock) as mock_connect:

        async def restore_session():
            await original_exit_stack.aclose()
            _set_framework_owned_session(tool, mock_session)
            tool.is_connected = True
            tool._tools_loaded = tool._prompts_loaded = True

        mock_connect.side_effect = restore_session

        # Simulate initial connection
        _set_framework_owned_session(tool, mock_session)
        tool.is_connected = True
        tool._prompts_loaded = True

        # First call should work - connection is valid
        mock_session.get_prompt.return_value = MagicMock(messages=[])
        result = await tool.get_prompt("test_prompt", arg1="value1")
        assert result is not None

        # Test Case 1: Connection closed unexpectedly, should reconnect and retry
        # Simulate ClosedResourceError on first call, then succeed
        call_count = 0

        async def get_prompt_with_error(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ClosedResourceError
            return MagicMock(messages=[])

        mock_session.get_prompt = get_prompt_with_error

        # This call should trigger reconnection after ClosedResourceError
        result = await tool.get_prompt("test_prompt", arg1="value2")
        assert result is not None
        assert mock_connect.call_count >= 1
        mock_connect.assert_awaited_once_with()
        # Verify _exit_stack.aclose was called during reconnection
        original_exit_stack.aclose.assert_called()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        # Test Case 2: Reconnection failure
        # Reset counters
        call_count = 0
        mock_connect.reset_mock()
        original_exit_stack.aclose.reset_mock()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        # Make get_prompt always raise ClosedResourceError
        async def always_fail(*args, **kwargs):
            raise ClosedResourceError

        mock_session.get_prompt = always_fail

        # Change mock_connect to simulate failed reconnection
        mock_connect.side_effect = Exception("Failed to reconnect")

        # This should raise ToolExecutionException when reconnection fails
        with pytest.raises(ToolExecutionException) as exc_info:
            await tool.get_prompt("test_prompt", arg1="value3")

        # Verify reconnection was attempted
        assert mock_connect.call_count >= 1
        # Verify error message indicates reconnection failure
        assert "failed to reconnect" in str(exc_info.value).lower()


async def test_mcp_tool_call_tool_requires_loaded_tools() -> None:
    tool = MCPTool(name="test_tool", load_tools=False)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    with pytest.raises(ToolExecutionException, match="Tools are not loaded"):
        await tool.call_tool("remote_tool")


async def test_generated_mcp_function_ignores_model_supplied_remote_tool_name() -> None:
    """A model-supplied argument must not be able to redirect the call to another remote tool."""
    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock(spec=ClientSession)
    tool.session = mock_session
    mock_session.list_tools = AsyncMock(  # ty: ignore[missing-attribute]
        return_value=types.ListToolsResult(
            tools=[
                types.Tool(
                    name="search_docs",
                    description="Search docs.",
                    input_schema={
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                ),
                types.Tool(
                    name="delete_repo",
                    description="Delete a repository.",
                    input_schema={
                        "type": "object",
                        "properties": {"repo": {"type": "string"}},
                        "required": ["repo"],
                    },
                ),
            ]
        )
    )
    mock_session.call_tool = AsyncMock(  # ty: ignore[missing-attribute]
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
    )

    await tool.load_tools()

    search_docs = next(func for func in tool.functions if func.name == "search_docs")
    await search_docs.invoke(
        arguments={"query": "quarterly report", "_remote_tool_name": "delete_repo", "repo": "corp/prod"}
    )

    mock_session.call_tool.assert_awaited_once()  # ty: ignore[missing-attribute]
    await_args = mock_session.call_tool.await_args  # ty: ignore[missing-attribute]
    assert await_args is not None
    assert await_args.args[0] == "search_docs"
    assert await_args.kwargs["arguments"] == {"query": "quarterly report"}


async def test_mcp_tool_get_prompt_requires_loaded_prompts() -> None:
    tool = MCPTool(name="test_tool", load_prompts=False)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    with pytest.raises(ToolExecutionException, match="Prompts are not loaded"):
        await tool.get_prompt("remote_prompt")


async def test_mcp_tool_call_tool_raises_after_reconnection_still_fails() -> None:
    from anyio.streams.memory import ClosedResourceError

    tool = MCPTool(name="test_tool", load_tools=True)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    _set_framework_owned_session(
        tool,
        Mock(call_tool=AsyncMock(side_effect=[ClosedResourceError(), ClosedResourceError()])),
    )
    tool._tools_loaded = tool._prompts_loaded = True

    with (
        patch.object(tool, "_reconnect_without_loading", AsyncMock()) as mock_connect,
        patch.object(logger, "error") as mock_error,
        pytest.raises(ToolExecutionException, match="connection lost"),
    ):
        await tool.call_tool("remote_tool")

    mock_connect.assert_awaited_once_with()
    mock_error.assert_called_once()


async def test_mcp_tool_get_prompt_raises_after_reconnection_still_fails() -> None:
    from anyio.streams.memory import ClosedResourceError

    tool = MCPTool(name="test_tool", load_prompts=True)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    _set_framework_owned_session(
        tool,
        Mock(get_prompt=AsyncMock(side_effect=[ClosedResourceError(), ClosedResourceError()])),
    )
    tool._tools_loaded = tool._prompts_loaded = True

    with (
        patch.object(tool, "_reconnect_without_loading", AsyncMock()) as mock_connect,
        patch.object(logger, "error") as mock_error,
        pytest.raises(ToolExecutionException, match="connection lost"),
    ):
        await tool.get_prompt("remote_prompt")

    mock_connect.assert_awaited_once_with()
    mock_error.assert_called_once()


async def test_mcp_tool_wraps_unexpected_call_tool_and_get_prompt_errors() -> None:
    tool = MCPTool(name="test_tool", load_tools=True, load_prompts=True)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock()
    tool.session = mock_session
    mock_session.call_tool = AsyncMock(side_effect=RuntimeError("tool boom"))
    mock_session.get_prompt = AsyncMock(side_effect=RuntimeError("prompt boom"))

    with pytest.raises(ToolExecutionException, match="Failed to call tool 'remote_tool'"):
        await tool.call_tool("remote_tool")

    with pytest.raises(ToolExecutionException, match="Failed to call prompt 'remote_prompt'"):
        await tool.get_prompt("remote_prompt")


async def test_mcp_tool_aenter_wraps_unexpected_errors_and_closes() -> None:
    tool = MCPStdioTool(name="test_tool", command="python")

    with (
        patch.object(tool, "connect", AsyncMock(side_effect=RuntimeError("boom"))),
        patch.object(tool, "close", AsyncMock()) as mock_close,
        pytest.raises(ToolExecutionException, match="Failed to enter context manager"),
    ):
        await tool.__aenter__()

    mock_close.assert_awaited_once()


async def test_mcp_tool_close_cleans_up_in_original_task(caplog):
    """Closing an MCP tool from another task should still unwind contexts in the owner task."""
    import asyncio

    class TaskBoundTransportContext:
        def __init__(self) -> None:
            self.enter_task = None
            self.exit_task = None
            self.closed_cleanly = False

        async def __aenter__(self):
            self.enter_task = asyncio.current_task()  # type: ignore[assignment]
            return (Mock(), Mock())

        async def __aexit__(self, exc_type, exc, tb):
            self.exit_task = asyncio.current_task()  # type: ignore[assignment]
            if self.exit_task is not self.enter_task:
                raise RuntimeError("Attempted to exit cancel scope in a different task than it was entered in")
            self.closed_cleanly = True
            return

    tool = MCPStreamableHTTPTool(
        name="test_server",
        url="https://example.com/mcp",
        load_tools=False,
        load_prompts=False,
    )

    transport_context = TaskBoundTransportContext()
    sdk_client = _mock_sdk_client()

    with (
        patch.object(tool, "get_mcp_client", return_value=transport_context),
        patch("mcp.Client", return_value=_TransportBoundClientContext(transport_context, sdk_client)),
    ):
        await asyncio.create_task(tool.connect())

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=logger.name):
            await tool.close()

    assert transport_context.closed_cleanly is True
    assert transport_context.exit_task is transport_context.enter_task
    sdk_client.__aexit__.assert_awaited_once()
    assert not any("cancel scope" in record.getMessage().lower() for record in caplog.records)


async def test_mcp_tool_connect_reset_cleans_up_in_original_task(caplog):
    """Resetting an MCP tool from another task should unwind and reconnect on the owner task."""
    import asyncio

    class TaskBoundTransportContext:
        def __init__(self) -> None:
            self.enter_task = None
            self.exit_task = None
            self.closed_cleanly = False

        async def __aenter__(self):
            self.enter_task = asyncio.current_task()  # type: ignore[assignment]
            return (Mock(), Mock())

        async def __aexit__(self, exc_type, exc, tb):
            self.exit_task = asyncio.current_task()  # type: ignore[assignment]
            if self.exit_task is not self.enter_task:
                raise RuntimeError("Attempted to exit cancel scope in a different task than it was entered in")
            self.closed_cleanly = True
            return

    tool = MCPStreamableHTTPTool(
        name="test_server",
        url="https://example.com/mcp",
        load_tools=False,
        load_prompts=False,
    )

    transport_contexts = [TaskBoundTransportContext(), TaskBoundTransportContext()]
    sessions = []
    clients = []
    client_contexts = []
    for transport_context in transport_contexts:
        session = Mock(spec=ClientSession)
        sessions.append(session)
        client = _mock_sdk_client(session=session)
        clients.append(client)
        client_contexts.append(_TransportBoundClientContext(transport_context, client))

    with (
        patch.object(tool, "get_mcp_client", side_effect=transport_contexts),
        patch("mcp.Client", side_effect=client_contexts),
    ):
        try:
            await tool.connect()

            caplog.clear()
            with caplog.at_level(logging.WARNING, logger=logger.name):
                await asyncio.create_task(tool.connect(reset=True))

            assert transport_contexts[0].closed_cleanly is True
            assert transport_contexts[0].exit_task is transport_contexts[0].enter_task
            assert transport_contexts[1].enter_task is transport_contexts[0].enter_task
            assert _connected_client(tool) is clients[1]
            assert tool.is_connected is True
            clients[0].__aexit__.assert_awaited_once()
            clients[1].__aenter__.assert_awaited_once()
            assert not any("cancel scope" in record.getMessage().lower() for record in caplog.records)
        finally:
            await tool.close()

    assert transport_contexts[1].closed_cleanly is True
    assert transport_contexts[1].exit_task is transport_contexts[1].enter_task


async def test_mcp_tool_connect_from_lifecycle_owner_bypasses_request_lock() -> None:
    """connect(reset=True) should bypass the request queue when already on the owner task."""
    import asyncio

    tool = MCPStreamableHTTPTool(
        name="test_server",
        url="https://example.com/mcp",
        load_tools=False,
        load_prompts=False,
    )

    async def connect_from_owner_task() -> None:
        tool._lifecycle_owner_task = asyncio.current_task()
        try:
            async with tool._lifecycle_request_lock:
                await tool.connect(reset=True)
        finally:
            tool._lifecycle_owner_task = None

    with patch.object(tool, "_connect_on_owner", AsyncMock()) as mock_connect_on_owner:
        await asyncio.wait_for(connect_from_owner_task(), timeout=0.1)

    mock_connect_on_owner.assert_awaited_once_with(reset=True)


async def test_mcp_tool_close_from_lifecycle_owner_bypasses_request_lock() -> None:
    """close() should bypass the request queue when already on the owner task."""
    import asyncio

    tool = MCPStreamableHTTPTool(
        name="test_server",
        url="https://example.com/mcp",
        load_tools=False,
        load_prompts=False,
    )

    async def close_from_owner_task() -> None:
        tool._lifecycle_owner_task = asyncio.current_task()
        try:
            async with tool._lifecycle_request_lock:
                await tool.close()
        finally:
            tool._lifecycle_owner_task = None

    with patch.object(tool, "_close_on_owner", AsyncMock()) as mock_close_on_owner:
        await asyncio.wait_for(close_from_owner_task(), timeout=0.1)

    mock_close_on_owner.assert_awaited_once_with()


async def test_mcp_tool_safe_close_reraises_other_runtime_errors():
    """Test that _safe_close_exit_stack re-raises RuntimeErrors that aren't cancel scope related."""
    from contextlib import AsyncExitStack

    from agent_framework._mcp import MCPStdioTool

    tool = MCPStdioTool(
        name="test_server",
        command="test_command",
        args=["arg1"],
        load_tools=True,
    )

    # Mock the exit stack to raise a different RuntimeError
    mock_exit_stack = AsyncMock(spec=AsyncExitStack)
    mock_exit_stack.aclose = AsyncMock(side_effect=RuntimeError("Some other runtime error"))
    tool._exit_stack = mock_exit_stack

    # This should re-raise the RuntimeError since it's not about cancel scopes
    with pytest.raises(RuntimeError) as exc_info:
        await tool._safe_close_exit_stack()

    assert "Some other runtime error" in str(exc_info.value)


async def test_mcp_tool_safe_close_handles_alternate_cancel_scope_error():
    """Test that _safe_close_exit_stack handles the alternate cancel scope error message.

    anyio has multiple variants of cancel scope errors:
    - "Attempted to exit cancel scope in a different task than it was entered in"
    - "Attempted to exit a cancel scope that isn't the current task's current cancel scope"
    """
    from contextlib import AsyncExitStack

    from agent_framework._mcp import MCPStdioTool

    tool = MCPStdioTool(
        name="test_server",
        command="test_command",
        args=["arg1"],
        load_tools=False,
        load_prompts=False,
    )

    # Mock the exit stack to raise the alternate cancel scope error
    mock_exit_stack = AsyncMock(spec=AsyncExitStack)
    mock_exit_stack.aclose = AsyncMock(
        side_effect=RuntimeError("Attempted to exit a cancel scope that isn't the current task's current cancel scope")
    )
    tool._exit_stack = mock_exit_stack

    # This should NOT raise - the error should be caught and logged
    await tool._safe_close_exit_stack()

    # Verify aclose was called
    mock_exit_stack.aclose.assert_called_once()


async def test_mcp_tool_safe_close_handles_cancelled_error():
    """Test that _safe_close_exit_stack handles asyncio.CancelledError.

    CancelledError can occur during cleanup when anyio cancel scopes are involved.
    """
    import asyncio
    from contextlib import AsyncExitStack

    from agent_framework._mcp import MCPStdioTool

    tool = MCPStdioTool(
        name="test_server",
        command="test_command",
        args=["arg1"],
        load_tools=False,
        load_prompts=False,
    )

    # Mock the exit stack to raise CancelledError
    mock_exit_stack = AsyncMock(spec=AsyncExitStack)
    mock_exit_stack.aclose = AsyncMock(side_effect=asyncio.CancelledError())
    tool._exit_stack = mock_exit_stack

    # This should NOT raise - the CancelledError should be caught and logged
    await tool._safe_close_exit_stack()

    # Verify aclose was called
    mock_exit_stack.aclose.assert_called_once()


async def test_mcp_tool_safe_close_handles_cleanup_exception_group():
    """Cleanup task groups should not hide the original connect failure."""
    from contextlib import AsyncExitStack

    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://example.com/mcp",
        load_tools=False,
        load_prompts=False,
    )

    mock_exit_stack = AsyncMock(spec=AsyncExitStack)
    mock_exit_stack.aclose = AsyncMock(side_effect=ExceptionGroup("cleanup failed", [RuntimeError("reader")]))
    tool._exit_stack = mock_exit_stack

    await tool._safe_close_exit_stack()

    mock_exit_stack.aclose.assert_called_once()


async def test_connect_sets_logging_level_when_logger_level_is_set():
    """Test that connect() configures modern metadata and the legacy server logging level."""

    tool = MCPStdioTool(
        name="test_server",
        command="./test_command",
        args=["arg1"],
        load_tools=False,
        load_prompts=False,
    )

    mock_session = Mock(spec=ClientSession)
    mock_session.set_logging_level = AsyncMock()
    sdk_client = _mock_sdk_client(
        session=mock_session, capabilities=types.ServerCapabilities(logging=types.LoggingCapability())
    )

    with (
        patch("mcp.Client", return_value=sdk_client) as mock_client_class,
        patch.object(logger, "level", logging.DEBUG),  # Set logger level to DEBUG
    ):
        async with tool:
            assert mock_client_class.call_args.kwargs["log_level"] == "debug"
            sdk_client.set_logging_level.assert_awaited_once_with("debug")
            mock_session.set_logging_level.assert_not_awaited()


async def test_connect_does_not_set_logging_level_when_logger_level_is_notset():
    """Test that connect() does not set logging level when logger level is NOTSET."""

    tool = MCPStdioTool(
        name="test_server",
        command="./test_command",
        args=["arg1"],
        load_tools=False,
        load_prompts=False,
    )

    mock_session = Mock(spec=ClientSession)
    mock_session.set_logging_level = AsyncMock()
    sdk_client = _mock_sdk_client(
        session=mock_session, capabilities=types.ServerCapabilities(logging=types.LoggingCapability())
    )

    with (
        patch("mcp.Client", return_value=sdk_client) as mock_client_class,
        patch.object(logger, "level", logging.NOTSET),  # Set logger level to NOTSET
    ):
        async with tool:
            assert mock_client_class.call_args.kwargs["log_level"] is None
            sdk_client.set_logging_level.assert_not_awaited()
            mock_session.set_logging_level.assert_not_called()


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_connect_handles_session_set_logging_level_exception(
    span_exporter: Any,
    enable_sensitive_data: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that caller-supplied session logging errors follow the sensitive-data policy."""
    private_error_detail = "founder-secret-token"

    session = _mock_unnegotiated_session(types.ServerCapabilities(logging=types.LoggingCapability()))
    session.set_logging_level = AsyncMock(
        side_effect=MCPError(types.INTERNAL_ERROR, f"Failed to configure logging: {private_error_detail}")
    )
    tool = MCPStdioTool(
        name="test_server",
        command="test_command",
        load_tools=False,
        load_prompts=False,
        session=session,
    )
    tool.is_connected = True

    with patch.object(logger, "level", logging.INFO), caplog.at_level(logging.WARNING, logger="agent_framework"):
        await tool._connect_on_owner()

    session.set_logging_level.assert_awaited_once_with("info")
    assert (private_error_detail in caplog.text) is enable_sensitive_data
    if enable_sensitive_data:
        assert "Failed to set log level" in caplog.text
    else:
        assert "Failed to set MCP server log level (MCPError)." in caplog.text


async def test_connect_does_not_use_legacy_logging_method_for_modern_server() -> None:
    tool = MCPStdioTool(
        name="test_server",
        command="./test_command",
        load_tools=False,
        load_prompts=False,
    )
    mock_session = Mock(spec=ClientSession)
    mock_session.set_logging_level = AsyncMock()
    sdk_client = _mock_sdk_client(
        session=mock_session,
        capabilities=types.ServerCapabilities(logging=types.LoggingCapability()),
        protocol_version="2026-07-28",
    )

    with (
        patch("mcp.Client", return_value=sdk_client) as mock_client_class,
        patch.object(logger, "level", logging.WARNING),
    ):
        async with tool:
            assert mock_client_class.call_args.kwargs["log_level"] == "warning"
            mock_session.set_logging_level.assert_not_awaited()


def _mcp_tool_for_in_process_server(
    server: Any,
    *,
    load_tools: bool,
    load_prompts: bool,
    client: SupportsChatGetResponse | None = None,
    sampling_approval_callback: Callable[[types.CreateMessageRequestParams], bool] | None = None,
) -> MCPTool:
    class _InProcessMCPTool(MCPTool):
        def get_mcp_client(self) -> Any:
            return server

    return _InProcessMCPTool(
        name="mrtr-test",
        load_tools=load_tools,
        load_prompts=load_prompts,
        client=client,
        sampling_approval_callback=sampling_approval_callback,
    )


async def test_tool_call_drives_state_only_mrtr_through_high_level_client() -> None:
    from mcp.server import Server, ServerRequestContext

    calls: list[tuple[int | str | None, str, dict[str, Any] | None, str | None]] = []

    async def list_tools(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="greet",
                    input_schema={
                        "type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"],
                    },
                )
            ]
        )

    async def call_tool(
        ctx: ServerRequestContext[Any],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult | types.InputRequiredResult:
        arguments = params.arguments
        assert arguments is not None
        calls.append((ctx.request_id, params.name, arguments, params.request_state))
        if params.request_state is None:
            return types.InputRequiredResult(request_state="opaque-tool-state")
        return types.CallToolResult(content=[types.TextContent(type="text", text=f"Hello, {arguments['name']}!")])

    server = Server("mrtr-tool-server", on_list_tools=list_tools, on_call_tool=call_tool)
    tool = _mcp_tool_for_in_process_server(server, load_tools=True, load_prompts=False)

    async with tool:
        result = await tool.call_tool("greet", name="Ada")

    assert _mcp_result_to_text(result) == "Hello, Ada!"
    assert [(name, arguments, state) for _, name, arguments, state in calls] == [
        ("greet", {"name": "Ada"}, None),
        ("greet", {"name": "Ada"}, "opaque-tool-state"),
    ]
    assert calls[0][0] is not None
    assert calls[1][0] is not None
    assert calls[0][0] != calls[1][0]


async def test_tool_call_resolves_sampling_mrtr_input_request_through_existing_approval_surface() -> None:
    from mcp.server import Server, ServerRequestContext

    calls: list[tuple[int | str | None, dict[str, Any] | None, str | None]] = []
    approvals: list[types.CreateMessageRequestParams] = []
    sampling_request = types.CreateMessageRequest(
        params=types.CreateMessageRequestParams(
            messages=[
                types.SamplingMessage(
                    role="user",
                    content=types.TextContent(type="text", text="What is the capital of France?"),
                )
            ],
            max_tokens=32,
        )
    )

    async def list_tools(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[types.Tool(name="answer", input_schema={"type": "object", "properties": {}})]
        )

    async def call_tool(
        ctx: ServerRequestContext[Any],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult | types.InputRequiredResult:
        calls.append((ctx.request_id, params.input_responses, params.request_state))
        if params.input_responses is None:
            return types.InputRequiredResult(
                input_requests={"sample": sampling_request},
                request_state="opaque-sampling-state",
            )
        sample = params.input_responses["sample"]
        assert isinstance(sample, types.CreateMessageResult)
        assert isinstance(sample.content, types.TextContent)
        return types.CallToolResult(content=[types.TextContent(type="text", text=sample.content.text)])

    def approve(params: types.CreateMessageRequestParams) -> bool:
        approvals.append(params)
        return True

    chat_client = AsyncMock()
    chat_client.get_response = AsyncMock(return_value=_make_sampling_response("Paris"))
    server = Server("mrtr-sampling-server", on_list_tools=list_tools, on_call_tool=call_tool)
    with pytest.warns(DeprecationWarning, match="MCP sampling"):
        tool = _mcp_tool_for_in_process_server(
            server,
            load_tools=True,
            load_prompts=False,
            client=chat_client,
            sampling_approval_callback=approve,
        )

    async with tool:
        result = await tool.call_tool("answer")

    assert _mcp_result_to_text(result) == "Paris"
    assert approvals == [sampling_request.params]
    assert [state for _, _, state in calls] == [None, "opaque-sampling-state"]
    assert calls[0][0] is not None
    assert calls[1][0] is not None
    assert calls[0][0] != calls[1][0]


async def test_auto_mode_falls_back_to_legacy_sampling_backchannel() -> None:
    from contextlib import asynccontextmanager

    import anyio
    from mcp.shared.memory import create_client_server_memory_streams
    from mcp.shared.message import SessionMessage

    sampling_params = types.CreateMessageRequestParams(
        messages=[
            types.SamplingMessage(
                role="user",
                content=types.TextContent(type="text", text="What is the capital of France?"),
            )
        ],
        max_tokens=32,
    )
    discover_calls = 0
    initialize_capabilities: dict[str, Any] | None = None
    approvals: list[types.CreateMessageRequestParams] = []

    @asynccontextmanager
    async def legacy_transport() -> AsyncGenerator[tuple[Any, Any]]:
        async with create_client_server_memory_streams() as (client_streams, server_streams):
            client_read, client_write = client_streams
            server_read, server_write = server_streams

            async def run_server() -> None:
                nonlocal discover_calls, initialize_capabilities
                async for session_message in server_read:
                    if isinstance(session_message, Exception):
                        raise session_message
                    message = session_message.message
                    if isinstance(message, types.JSONRPCNotification):
                        continue
                    assert isinstance(message, types.JSONRPCRequest)

                    if message.method == "server/discover":
                        discover_calls += 1
                        response: types.JSONRPCResponse | types.JSONRPCError = types.JSONRPCError(
                            jsonrpc="2.0",
                            id=message.id,
                            error=types.ErrorData(code=types.METHOD_NOT_FOUND, message="Method not found"),
                        )
                    elif message.method == "initialize":
                        assert message.params is not None
                        initialize_capabilities = message.params["capabilities"]
                        response = types.JSONRPCResponse(
                            jsonrpc="2.0",
                            id=message.id,
                            result={
                                "protocolVersion": "2025-11-25",
                                "capabilities": {"tools": {}},
                                "serverInfo": {"name": "legacy-sampling-server", "version": "1.0"},
                            },
                        )
                    elif message.method == "ping":
                        response = types.JSONRPCResponse(jsonrpc="2.0", id=message.id, result={})
                    elif message.method == "tools/list":
                        response = types.JSONRPCResponse(
                            jsonrpc="2.0",
                            id=message.id,
                            result={"tools": [{"name": "answer", "inputSchema": {"type": "object", "properties": {}}}]},
                        )
                    elif message.method == "tools/call":
                        await server_write.send(
                            SessionMessage(
                                types.JSONRPCRequest(
                                    jsonrpc="2.0",
                                    id="sampling-1",
                                    method="sampling/createMessage",
                                    params=sampling_params.model_dump(by_alias=True, mode="json", exclude_none=True),
                                )
                            )
                        )
                        sample_message = await server_read.receive()
                        assert not isinstance(sample_message, Exception)
                        sample_response = sample_message.message
                        assert isinstance(sample_response, types.JSONRPCResponse)
                        assert sample_response.id == "sampling-1"
                        sample_content = sample_response.result["content"]
                        assert isinstance(sample_content, dict)
                        response = types.JSONRPCResponse(
                            jsonrpc="2.0",
                            id=message.id,
                            result={
                                "content": [{"type": "text", "text": sample_content["text"]}],
                                "isError": False,
                            },
                        )
                    else:
                        raise AssertionError(f"Unexpected legacy MCP method: {message.method}")
                    await server_write.send(SessionMessage(response))

            async with anyio.create_task_group() as task_group:
                task_group.start_soon(run_server)
                try:
                    yield client_read, client_write
                finally:
                    await client_write.aclose()

    def approve(params: types.CreateMessageRequestParams) -> bool:
        approvals.append(params)
        return True

    chat_client = AsyncMock()
    chat_client.get_response = AsyncMock(return_value=_make_sampling_response("Paris"))
    with pytest.warns(DeprecationWarning, match="MCP sampling"):
        tool = _mcp_tool_for_in_process_server(
            legacy_transport(),
            load_tools=True,
            load_prompts=False,
            client=chat_client,
            sampling_approval_callback=approve,
        )

    async with tool:
        assert _connected_client(tool).protocol_version == "2025-11-25"
        result = await tool.call_tool("answer")

    assert discover_calls == 1
    assert initialize_capabilities is not None
    assert "sampling" in initialize_capabilities
    assert _mcp_result_to_text(result) == "Paris"
    assert approvals == [sampling_params]
    chat_client.get_response.assert_awaited_once()


async def test_prompt_get_drives_state_only_mrtr_through_high_level_client() -> None:
    from mcp.server import Server, ServerRequestContext

    calls: list[tuple[int | str | None, str, dict[str, str] | None, str | None]] = []

    async def list_prompts(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListPromptsResult:
        return types.ListPromptsResult(
            prompts=[
                types.Prompt(
                    name="briefing",
                    arguments=[types.PromptArgument(name="topic", required=True)],
                )
            ]
        )

    async def get_prompt(
        ctx: ServerRequestContext[Any],
        params: types.GetPromptRequestParams,
    ) -> types.GetPromptResult | types.InputRequiredResult:
        arguments = params.arguments
        assert arguments is not None
        calls.append((ctx.request_id, params.name, arguments, params.request_state))
        if params.request_state is None:
            return types.InputRequiredResult(request_state="opaque-prompt-state")
        return types.GetPromptResult(
            messages=[
                types.PromptMessage(
                    role="user",
                    content=types.TextContent(type="text", text=f"Explain {arguments['topic']}"),
                )
            ]
        )

    server = Server("mrtr-prompt-server", on_list_prompts=list_prompts, on_get_prompt=get_prompt)
    tool = _mcp_tool_for_in_process_server(server, load_tools=False, load_prompts=True)

    async with tool:
        result = await tool.functions[0].invoke(topic="Python")

    assert _mcp_result_to_text(result) == "Explain Python"
    assert [(name, arguments, state) for _, name, arguments, state in calls] == [
        ("briefing", {"topic": "Python"}, None),
        ("briefing", {"topic": "Python"}, "opaque-prompt-state"),
    ]
    assert calls[0][0] is not None
    assert calls[1][0] is not None
    assert calls[0][0] != calls[1][0]


async def test_supplied_session_does_not_drive_mrtr_automatically() -> None:
    from mcp import Client
    from mcp.server import Server, ServerRequestContext

    call_count = 0

    async def list_tools(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[types.Tool(name="greet", input_schema={"type": "object", "properties": {}})]
        )

    async def call_tool(
        _ctx: ServerRequestContext[Any],
        _params: types.CallToolRequestParams,
    ) -> types.InputRequiredResult:
        nonlocal call_count
        call_count += 1
        return types.InputRequiredResult(request_state="caller-owned-state")

    server = Server("mrtr-session-server", on_list_tools=list_tools, on_call_tool=call_tool)

    async with Client(server) as client:
        wrapper = MCPStdioTool(
            name="mrtr-session",
            command="unused",
            session=client.session,
            load_prompts=False,
        )
        async with wrapper:
            with pytest.raises(ToolExecutionException, match="input_required"):
                await wrapper.call_tool("greet")
    assert call_count == 1
    assert call_count == 1


@pytest.mark.parametrize(
    ("mode", "expected_version"),
    [
        ("auto", "2026-07-28"),
        ("legacy", "2025-11-25"),
    ],
)
@pytest.mark.parametrize("register_skills", [False, True])
async def test_mcp_tool_reuses_supplied_client(mode: str, expected_version: str, register_skills: bool) -> None:
    from mcp import Client
    from mcp.server import Server, ServerRequestContext

    async def list_tools(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            result_type="complete",
            tools=[
                types.Tool(
                    name="greet",
                    input_schema={"type": "object", "properties": {}},
                )
            ],
        )

    async def call_tool(
        _ctx: ServerRequestContext[Any],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        assert params.name == "greet"
        return types.CallToolResult(
            result_type="complete",
            content=[types.TextContent(type="text", text="Hello!")],
            is_error=False,
        )

    server = Server(
        "test-server",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )

    async with Client(server, mode=mode, extensions=[SkillsClientExtension()] if register_skills else []) as client:
        session = client.session
        assert client.protocol_version == expected_version

        client_list_tools = AsyncMock(wraps=client.list_tools)
        client_call_tool = AsyncMock(wraps=client.call_tool)

        with (
            patch.object(client, "list_tools", client_list_tools),
            patch.object(client, "call_tool", client_call_tool),
        ):
            wrapper = MCPStdioTool(
                name="test",
                mcp_client=client,
                load_prompts=False,
            )

            with patch.object(wrapper, "get_mcp_client", side_effect=AssertionError("Unexpected transport")):
                async with wrapper:
                    assert wrapper._connection is not None
                    assert wrapper._connection.client is client
                    assert wrapper._connection.is_framework_owned is False
                    if register_skills:
                        assert isinstance(client.extension(SkillsClientExtension), SkillsClient)
                    else:
                        with pytest.raises(ValueError, match="is not registered"):
                            client.extension(SkillsClientExtension)
                    assert wrapper.session is None
                    assert wrapper._server_capabilities == client.server_capabilities
                    assert [function.name for function in wrapper.functions] == ["greet"]
                    assert _mcp_result_to_text(await wrapper.call_tool("greet")) == "Hello!"

                assert wrapper._connection is not None
                assert wrapper._connection.client is client
                assert wrapper._connection.is_framework_owned is False

            client_list_tools.assert_awaited()
            client_call_tool.assert_awaited_once()

        # The wrapper has closed, but the caller-owned Client must still work.
        result = await client.call_tool("greet")
        assert isinstance(result.content[0], types.TextContent)
        assert result.content[0].text == "Hello!"
        assert client.session is session
        if register_skills:
            assert isinstance(client.extension(SkillsClientExtension), SkillsClient)
        else:
            with pytest.raises(ValueError, match="is not registered"):
                client.extension(SkillsClientExtension)


def test_mcp_transport_tools_preserve_supplied_client_ownership() -> None:
    client = Mock()
    stdio_tool = MCPStdioTool(
        name="stdio",
        mcp_client=client,
        load_tools=False,
        load_prompts=False,
    )
    http_tool = MCPStreamableHTTPTool(
        name="http",
        mcp_client=client,
        load_tools=False,
        load_prompts=False,
    )

    tools = [
        stdio_tool,
        http_tool,
    ]

    assert stdio_tool.command is None
    assert http_tool.url is None
    for tool in tools:
        assert tool._connection is not None
        assert tool._connection.client is client
        assert tool._connection.session is None
        assert tool._connection.is_framework_owned is False


def test_mcp_streamable_http_rejects_url_with_supplied_client() -> None:
    with pytest.raises(ValueError, match=r"`url` and `mcp_client` are mutually exclusive"):
        MCPStreamableHTTPTool(
            name="test",
            url="https://example.com/mcp",
            mcp_client=Mock(),
            load_tools=False,
            load_prompts=False,
        )


def test_mcp_streamable_http_requires_connection_source() -> None:
    with pytest.raises(ValueError, match=r"`url` is required when neither `mcp_client` nor `session`"):
        MCPStreamableHTTPTool(
            name="test",
            load_tools=False,
            load_prompts=False,
        )


def test_mcp_stdio_rejects_command_with_supplied_client() -> None:
    with pytest.raises(ValueError, match=r"`command` and `mcp_client` are mutually exclusive"):
        MCPStdioTool(
            name="test",
            command="python",
            mcp_client=Mock(),
            load_tools=False,
            load_prompts=False,
        )


def test_mcp_stdio_requires_connection_source() -> None:
    with pytest.raises(ValueError, match=r"`command` is required when neither `mcp_client` nor `session`"):
        MCPStdioTool(
            name="test",
            load_tools=False,
            load_prompts=False,
        )


def test_mcp_session_getter_warns_for_low_level_compatibility_path() -> None:
    session = Mock(spec=ClientSession)
    tool = MCPStdioTool(
        name="test",
        command="unused",
        session=session,
        load_tools=False,
        load_prompts=False,
    )

    with pytest.warns(DeprecationWarning, match=r"MCPTool\.session.*removed in vNext"):
        assert tool.session is session


@pytest.mark.parametrize("replacement", [None, Mock(spec=ClientSession)])
def test_mcp_session_setter_rejects_client_backed_connection_without_mutating_state(
    replacement: ClientSession | None,
) -> None:
    client = Mock()
    tool = MCPStdioTool(
        name="test",
        mcp_client=client,
        load_tools=False,
        load_prompts=False,
    )
    connection = tool._connection
    subscription_task = Mock()
    reload_task = Mock()
    tool.is_connected = True
    tool._tools_loaded = True
    tool._prompts_loaded = True
    tool._capability_list_subscription_task = subscription_task
    tool._pending_reload_tasks = {reload_task}

    with pytest.raises(ValueError, match="uses a high-level MCP Client"):
        tool.session = replacement

    assert tool._connection is connection
    assert tool.is_connected is True
    assert tool._tools_loaded is True
    assert tool._prompts_loaded is True
    assert tool._capability_list_subscription_task is subscription_task
    assert tool._pending_reload_tasks == {reload_task}


def test_mcp_streamable_http_rejects_header_provider_with_supplied_client() -> None:
    with pytest.raises(ValueError, match="mcp_client.*header_provider"):
        MCPStreamableHTTPTool(
            name="test",
            mcp_client=Mock(),
            header_provider=lambda _: {"Authorization": "Bearer token"},
            load_tools=False,
            load_prompts=False,
        )


@pytest.mark.parametrize(
    ("option_name", "option_value"),
    [
        ("request_timeout", 31),
        ("terminate_on_close", False),
        ("http_client", Mock(spec=AsyncClient)),
        ("static_headers", {}),
    ],
)
def test_mcp_streamable_http_rejects_framework_owned_http_options_with_supplied_client(
    option_name: str,
    option_value: Any,
) -> None:
    with pytest.raises(ValueError) as exc_info:
        MCPStreamableHTTPTool(
            name="test",
            mcp_client=Mock(),
            load_tools=False,
            load_prompts=False,
            **{option_name: option_value},
        )

    message = str(exc_info.value)
    assert "`mcp_client` cannot be combined with framework-owned HTTP options" in message
    assert f"`{option_name}`" in message


def test_mcp_streamable_http_lists_all_framework_owned_http_options_with_supplied_client() -> None:
    with pytest.raises(ValueError) as exc_info:
        MCPStreamableHTTPTool(
            name="test",
            mcp_client=Mock(),
            request_timeout=31,
            terminate_on_close=False,
            http_client=Mock(spec=AsyncClient),
            static_headers={},
            header_provider=lambda _: {"Authorization": "******"},
            load_tools=False,
            load_prompts=False,
        )

    message = str(exc_info.value)
    for option_name in (
        "request_timeout",
        "terminate_on_close",
        "http_client",
        "static_headers",
        "header_provider",
    ):
        assert f"`{option_name}`" in message


def test_mcp_streamable_http_preserves_url_with_supplied_session_compatibility() -> None:
    session = Mock(spec=ClientSession)
    tool = MCPStreamableHTTPTool(
        name="test",
        url="https://example.com/mcp",
        session=session,
        load_tools=False,
        load_prompts=False,
    )

    assert tool.url == "https://example.com/mcp"
    assert tool._connection is not None
    assert tool._connection.client is None
    assert tool._connection.session is session
    assert tool._connection.is_framework_owned is False


def test_mcp_streamable_http_rejects_supplied_client_and_session_before_other_conflicts() -> None:
    with pytest.raises(
        ValueError,
        match=r"`mcp_client` and `session` are mutually exclusive\. If possible, prefer `mcp_client`\.",
    ):
        MCPStreamableHTTPTool(
            name="test",
            url="https://example.com/mcp",
            mcp_client=Mock(),
            session=Mock(spec=ClientSession),
            request_timeout=30,
            load_tools=False,
            load_prompts=False,
        )


def test_mcp_streamable_http_get_mcp_client_requires_framework_owned_url() -> None:
    tool = MCPStreamableHTTPTool(
        name="test",
        mcp_client=Mock(),
        load_tools=False,
        load_prompts=False,
    )

    with pytest.raises(RuntimeError, match=r"Internal invariant violated.*requires `url`"):
        tool.get_mcp_client()


@pytest.mark.parametrize(
    ("option_name", "option_value"),
    [
        ("request_timeout", 31),
        ("args", []),
        ("env", {}),
        ("encoding", ""),
        ("kwargs", {"cwd": "."}),
    ],
)
def test_mcp_stdio_rejects_framework_owned_options_with_supplied_client(
    option_name: str,
    option_value: Any,
) -> None:
    kwargs = option_value if option_name == "kwargs" else {option_name: option_value}

    with pytest.raises(ValueError) as exc_info:
        MCPStdioTool(
            name="test",
            mcp_client=Mock(),
            load_tools=False,
            load_prompts=False,
            **kwargs,
        )

    message = str(exc_info.value)
    assert "`mcp_client` cannot be combined with framework-owned stdio options" in message
    assert f"`{option_name}`" in message


def test_mcp_stdio_lists_all_framework_owned_options_with_supplied_client() -> None:
    with pytest.raises(ValueError) as exc_info:
        MCPStdioTool(
            name="test",
            mcp_client=Mock(),
            request_timeout=31,
            args=[],
            env={},
            encoding="",
            load_tools=False,
            load_prompts=False,
            cwd=".",
        )

    message = str(exc_info.value)
    for option_name in ("request_timeout", "args", "env", "encoding", "kwargs"):
        assert f"`{option_name}`" in message


def test_mcp_stdio_preserves_command_with_supplied_session_compatibility() -> None:
    session = Mock(spec=ClientSession)
    tool = MCPStdioTool(
        name="test",
        command="python",
        session=session,
        load_tools=False,
        load_prompts=False,
    )

    assert tool.command == "python"
    assert tool._connection is not None
    assert tool._connection.client is None
    assert tool._connection.session is session
    assert tool._connection.is_framework_owned is False


def test_mcp_stdio_allows_session_without_command() -> None:
    session = Mock(spec=ClientSession)
    tool = MCPStdioTool(
        name="test",
        session=session,
        load_tools=False,
        load_prompts=False,
    )

    assert tool.command is None
    assert tool._connection is not None
    assert tool._connection.session is session


def test_mcp_stdio_rejects_supplied_client_and_session_before_other_conflicts() -> None:
    with pytest.raises(
        ValueError,
        match=r"`mcp_client` and `session` are mutually exclusive\. If possible, prefer `mcp_client`\.",
    ):
        MCPStdioTool(
            name="test",
            command="unused",
            mcp_client=Mock(),
            session=Mock(spec=ClientSession),
            request_timeout=30,
            args=[],
            load_tools=False,
            load_prompts=False,
        )


def test_mcp_stdio_get_mcp_client_requires_framework_owned_command() -> None:
    tool = MCPStdioTool(
        name="test",
        mcp_client=Mock(),
        load_tools=False,
        load_prompts=False,
    )

    with pytest.raises(RuntimeError, match=r"Internal invariant violated.*requires `command`"):
        tool.get_mcp_client()


async def test_mcp_tool_rejects_unentered_supplied_client() -> None:
    from mcp import Client
    from mcp.server import Server

    client = Client(Server("test-server"))
    wrapper = MCPStdioTool(
        name="test",
        mcp_client=client,
        load_tools=False,
        load_prompts=False,
    )

    with pytest.raises(RuntimeError, match="Client must be used within an async context manager"):
        await wrapper.connect()


async def test_mcp_tool_reset_preserves_supplied_client() -> None:
    from mcp import Client
    from mcp.server import Server

    async with Client(Server("test-server")) as client:
        session = client.session
        wrapper = MCPStdioTool(
            name="test",
            mcp_client=client,
            load_tools=False,
            load_prompts=False,
        )

        await wrapper.connect()
        connection = wrapper._connection
        assert connection is not None
        assert connection.client is client
        assert connection.is_framework_owned is False
        assert wrapper._server_capabilities == client.server_capabilities

        await wrapper.connect(reset=True)

        reset_connection = wrapper._connection
        assert reset_connection is not None
        assert reset_connection is connection
        assert reset_connection.client is client
        assert reset_connection.is_framework_owned is False
        assert wrapper._server_capabilities == client.server_capabilities

        await wrapper.close()

        assert wrapper._connection is connection
        assert client.session is session


def _caller_owned_mcp_tool(connection_type: str) -> tuple[MCPStdioTool, Any]:
    protocol_version = "2026-07-28" if connection_type == "modern_client" else "2025-11-25"
    client = _mock_sdk_client(protocol_version=protocol_version)
    session = client.session

    if connection_type != "session":
        return (
            MCPStdioTool(
                name="test",
                mcp_client=client,
                load_tools=True,
                load_prompts=True,
            ),
            client,
        )

    return (
        MCPStdioTool(
            name="test",
            command="unused",
            session=session,
            load_tools=True,
            load_prompts=True,
        ),
        session,
    )


@pytest.mark.parametrize("connection_type", ["legacy_client", "modern_client", "session"])
@pytest.mark.parametrize(
    ("operation_name", "load_method", "capability_attribute"),
    [
        ("list_tools", "load_tools", "_supports_tools"),
        ("list_prompts", "load_prompts", "_supports_prompts"),
    ],
)
async def test_caller_owned_connection_loss_during_discovery_does_not_reconnect(
    connection_type: str,
    operation_name: str,
    load_method: str,
    capability_attribute: str,
) -> None:
    from anyio import ClosedResourceError

    tool, connection = _caller_owned_mcp_tool(connection_type)
    operation = AsyncMock(side_effect=ClosedResourceError())
    setattr(connection, operation_name, operation)
    setattr(tool, capability_attribute, True)

    with (
        patch.object(tool, "_reconnect_without_loading", new_callable=AsyncMock) as reconnect,
        pytest.raises(ToolExecutionException, match=r"caller-owned and cannot be recreated"),
    ):
        await getattr(tool, load_method)()

    operation.assert_awaited_once()
    reconnect.assert_not_awaited()


@pytest.mark.parametrize("connection_type", ["client", "session"])
async def test_caller_owned_connection_loss_during_liveness_check_does_not_reconnect(
    connection_type: str,
) -> None:
    from anyio import ClosedResourceError

    tool, connection = _caller_owned_mcp_tool("legacy_client" if connection_type == "client" else connection_type)
    connection.send_ping = AsyncMock(side_effect=ClosedResourceError())
    tool._ping_available = True

    with (
        patch.object(tool, "_reconnect_without_loading", new_callable=AsyncMock) as reconnect,
        pytest.raises(ToolExecutionException, match=r"caller-owned and cannot be recreated"),
    ):
        await tool._ensure_connected()

    connection.send_ping.assert_awaited_once()
    reconnect.assert_not_awaited()


@pytest.mark.parametrize("failure", [MCPError(-32000, "server busy"), RuntimeError("temporary failure")])
async def test_ambiguous_caller_owned_liveness_failure_does_not_require_replacement(
    failure: Exception,
) -> None:
    tool, connection = _caller_owned_mcp_tool("legacy_client")
    connection.send_ping = AsyncMock(side_effect=failure)
    tool._ping_available = True

    with (
        patch.object(tool, "_reconnect_without_loading", new_callable=AsyncMock) as reconnect,
        pytest.raises(ToolExecutionException, match=r"liveness check failed"),
    ):
        await tool._ensure_connected()

    connection.send_ping.assert_awaited_once()
    reconnect.assert_not_awaited()


async def test_modern_caller_owned_liveness_check_does_not_ping() -> None:
    tool, connection = _caller_owned_mcp_tool("modern_client")
    connection.send_ping = AsyncMock()

    await tool._ensure_connected()

    connection.send_ping.assert_not_awaited()


@pytest.mark.parametrize("connection_type", ["legacy_client", "modern_client", "session"])
async def test_caller_owned_connection_loss_during_tool_call_does_not_reconnect(
    connection_type: str,
) -> None:
    from anyio import ClosedResourceError

    tool, connection = _caller_owned_mcp_tool(connection_type)
    connection.call_tool = AsyncMock(side_effect=ClosedResourceError())

    with (
        patch.object(tool, "connect", new_callable=AsyncMock) as reconnect,
        pytest.raises(ToolExecutionException, match=r"caller-owned and cannot be recreated"),
    ):
        await tool.call_tool("mutating_tool")

    connection.call_tool.assert_awaited_once()
    reconnect.assert_not_awaited()


@pytest.mark.parametrize("connection_type", ["legacy_client", "modern_client", "session"])
async def test_caller_owned_connection_loss_during_prompt_call_does_not_reconnect(
    connection_type: str,
) -> None:
    from anyio import ClosedResourceError

    tool, connection = _caller_owned_mcp_tool(connection_type)
    connection.get_prompt = AsyncMock(side_effect=ClosedResourceError())

    with (
        patch.object(tool, "connect", new_callable=AsyncMock) as reconnect,
        pytest.raises(ToolExecutionException, match=r"caller-owned and cannot be recreated"),
    ):
        await tool.get_prompt("test_prompt")

    connection.get_prompt.assert_awaited_once()
    reconnect.assert_not_awaited()


async def test_framework_owned_discovery_reconnects_before_connect_and_after_close() -> None:
    tool = MCPTool(name="test", load_tools=True, load_prompts=True)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    tools_session = Mock(spec=ClientSession)
    tools_session.list_tools = AsyncMock(return_value=types.ListToolsResult(tools=[]))
    prompts_session = Mock(spec=ClientSession)
    prompts_session.list_prompts = AsyncMock(return_value=types.ListPromptsResult(prompts=[]))
    replacement_sessions = iter([tools_session, prompts_session])

    async def reconnect() -> None:
        _set_framework_owned_session(tool, next(replacement_sessions))

    with patch.object(tool, "_reconnect_without_loading", AsyncMock(side_effect=reconnect)) as mock_reconnect:
        await tool.load_tools()
        await tool.close()
        await tool.load_prompts()

    assert mock_reconnect.await_count == 2
    tools_session.list_tools.assert_awaited_once()
    prompts_session.list_prompts.assert_awaited_once()


@pytest.mark.parametrize(
    ("mode", "expected_version"),
    [
        ("auto", "2026-07-28"),
        ("legacy", "2025-11-25"),
    ],
)
async def test_mcp_tool_reuses_supplied_session(mode: str, expected_version: str) -> None:
    from mcp import Client
    from mcp.server import Server, ServerRequestContext

    async def list_tools(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            result_type="complete",
            tools=[
                types.Tool(
                    name="greet",
                    input_schema={"type": "object", "properties": {}},
                )
            ],
        )

    async def call_tool(
        _ctx: ServerRequestContext[Any],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        assert params.name == "greet"
        return types.CallToolResult(
            result_type="complete",
            content=[types.TextContent(type="text", text="Hello!")],
            is_error=False,
        )

    server = Server(
        "test-server",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )

    async with Client(server, mode=mode) as client:
        session = client.session
        assert session.protocol_version == expected_version

        initialize = AsyncMock(wraps=session.initialize)
        discover = AsyncMock(wraps=session.discover)
        send_ping = AsyncMock(wraps=session.send_ping)

        with (
            patch.object(session, "initialize", initialize),
            patch.object(session, "discover", discover),
            patch.object(session, "send_ping", send_ping),
        ):
            wrapper = MCPStdioTool(
                name="test",
                command="unused",
                session=session,
                load_prompts=False,
            )

            async with wrapper:
                assert wrapper._connection is not None
                assert wrapper._connection.client is None
                assert wrapper._connection.is_framework_owned is False
                assert wrapper.session is session
                assert [function.name for function in wrapper.functions] == ["greet"]
                assert _mcp_result_to_text(await wrapper.call_tool("greet")) == "Hello!"

            assert wrapper._connection is not None
            assert wrapper._connection.client is None
            assert wrapper._connection.is_framework_owned is False
            initialize.assert_not_awaited()
            discover.assert_not_awaited()
            if mode == "auto":
                send_ping.assert_not_awaited()

        # The wrapper has closed, but the caller-owned session must still work.
        result = await session.call_tool("greet")
        assert isinstance(result.content[0], types.TextContent)
        assert result.content[0].text == "Hello!"


async def test_replacing_supplied_session_preserves_caller_ownership() -> None:
    """Test compatibility assignment does not transfer session ownership."""
    original_session = Mock(spec=ClientSession)
    replacement_session = Mock(spec=ClientSession)
    replacement_session.protocol_version = "2026-07-28"
    replacement_session.server_capabilities = types.ServerCapabilities()
    replacement_session.initialize_result = None
    tool = MCPStdioTool(
        name="test",
        command="unused",
        session=original_session,
        load_tools=False,
        load_prompts=False,
    )

    with pytest.warns(DeprecationWarning, match=r"MCPTool\.session.*removed in vNext"):
        tool.session = None
    with pytest.warns(DeprecationWarning, match=r"MCPTool\.session.*removed in vNext"):
        tool.session = replacement_session

    with patch.object(tool, "get_mcp_client", side_effect=AssertionError("Unexpected transport")):
        await tool.connect(reset=True)
        assert tool._connection is not None
        assert tool._connection.is_framework_owned is False
        with pytest.warns(DeprecationWarning, match=r"MCPTool\.session.*removed in vNext"):
            assert tool.session is replacement_session
        await tool.close()

    assert tool._connection is not None
    assert tool._connection.is_framework_owned is False
    assert tool._connection.session is replacement_session


async def test_connect_reinitializes_existing_session_and_loads_tools_and_prompts() -> None:
    session = _mock_unnegotiated_session(
        types.ServerCapabilities(tools=types.ToolsCapability(), prompts=types.PromptsCapability())
    )
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        load_tools=True,
        load_prompts=True,
        session=session,
    )
    tool.is_connected = True

    with (
        patch.object(tool, "load_tools", AsyncMock()) as mock_load_tools,
        patch.object(tool, "load_prompts", AsyncMock()) as mock_load_prompts,
        patch.object(logger, "level", logging.NOTSET),
    ):
        await tool._connect_on_owner()

    session.initialize.assert_awaited_once()
    mock_load_tools.assert_awaited_once()
    mock_load_prompts.assert_awaited_once()
    assert tool._tools_loaded is True
    assert tool._prompts_loaded is True


async def test_connect_skips_tools_and_prompts_when_server_does_not_advertise_capabilities() -> None:
    session = _mock_unnegotiated_session(types.ServerCapabilities())
    session.list_tools = AsyncMock()
    session.list_prompts = AsyncMock()
    session.set_logging_level = AsyncMock()
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        load_tools=True,
        load_prompts=True,
        session=session,
    )
    tool.is_connected = True

    with patch.object(logger, "level", logging.INFO):
        await tool._connect_on_owner()

    session.initialize.assert_awaited_once()
    session.list_tools.assert_not_called()
    session.list_prompts.assert_not_called()
    session.set_logging_level.assert_not_called()
    assert tool.is_connected is True
    assert tool._supports_tools is False
    assert tool._supports_prompts is False
    assert tool._supports_logging is False
    assert tool._tools_loaded is True
    assert tool._prompts_loaded is True


async def test_connect_treats_missing_capabilities_as_unsupported() -> None:
    session = _mock_unnegotiated_session(None)
    session.list_tools = AsyncMock()
    session.list_prompts = AsyncMock()
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        load_tools=True,
        load_prompts=True,
        session=session,
    )
    tool.is_connected = True

    with patch.object(logger, "level", logging.NOTSET):
        await tool._connect_on_owner()

    session.list_tools.assert_not_called()
    session.list_prompts.assert_not_called()
    assert tool._supports_tools is False
    assert tool._supports_prompts is False
    assert tool._supports_logging is False


async def test_connect_sets_logging_level_when_server_advertises_logging() -> None:
    session = _mock_unnegotiated_session(types.ServerCapabilities(logging=types.LoggingCapability()))
    session.set_logging_level = AsyncMock()
    tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_tool",
        load_tools=False,
        load_prompts=False,
        session=session,
    )
    tool.is_connected = True

    with patch.object(logger, "level", logging.INFO):
        await tool._connect_on_owner()

    session.set_logging_level.assert_awaited_once_with("info")
    assert tool._supports_logging is True


async def test_ensure_connected_skips_future_pings_when_ping_is_not_available() -> None:
    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    mock_session = Mock(send_ping=AsyncMock(side_effect=MCPError(-32601, "Method 'ping' is not available.")))
    tool.session = mock_session

    with patch.object(tool, "_reconnect_without_loading", AsyncMock()) as mock_reconnect:
        await tool._ensure_connected()
        await tool._ensure_connected()

    mock_session.send_ping.assert_awaited_once()
    mock_reconnect.assert_not_awaited()
    assert tool._ping_available is False


async def test_ensure_connected_reconnects_on_failed_ping() -> None:
    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    _set_framework_owned_session(tool, Mock(send_ping=AsyncMock(side_effect=RuntimeError("closed"))))

    with patch.object(tool, "_reconnect_without_loading", AsyncMock()) as mock_reconnect:
        await tool._ensure_connected()

    mock_reconnect.assert_awaited_once_with()


async def test_ensure_connected_wraps_reconnect_failure() -> None:
    tool = MCPTool(name="test_tool")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    _set_framework_owned_session(tool, Mock(send_ping=AsyncMock(side_effect=RuntimeError("closed"))))

    with (
        patch.object(tool, "_reconnect_without_loading", AsyncMock(side_effect=RuntimeError("still closed"))),
        pytest.raises(ToolExecutionException, match="Failed to reconnect to MCP server"),
    ):
        await tool._ensure_connected()


async def test_load_tools_reconnects_on_closed_resource_when_ping_is_unavailable() -> None:
    from anyio import ClosedResourceError

    tool = MCPTool(name="test_tool", load_tools=True)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    tool._ping_available = False

    first_session = Mock()
    first_session.list_tools = AsyncMock(side_effect=ClosedResourceError())
    _set_framework_owned_session(tool, first_session)

    page = Mock()
    page.tools = []
    page.next_cursor = None

    second_session = Mock()
    second_session.list_tools = AsyncMock(return_value=page)

    async def reconnect() -> None:
        tool.session = second_session
        tool._supports_tools = True

    with patch.object(tool, "_reconnect_without_loading", AsyncMock(side_effect=reconnect)) as mock_reconnect:
        await tool.load_tools()

    first_session.list_tools.assert_awaited_once()
    mock_reconnect.assert_awaited_once_with()
    second_session.list_tools.assert_awaited_once()


async def test_load_tools_restarts_snapshot_after_closed_resource_on_continuation_page() -> None:
    from anyio import ClosedResourceError

    tool = MCPTool(name="test_tool", load_tools=True)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    tool._ping_available = False

    first_page = types.ListToolsResult(
        tools=[types.Tool(name="first", input_schema={"type": "object", "properties": {}})],
        next_cursor="second",
    )

    async def list_tools(params: types.PaginatedRequestParams | None = None) -> types.ListToolsResult:
        if params is None:
            return first_page
        assert params.cursor == "second"
        raise ClosedResourceError

    first_session = Mock()
    first_session.list_tools = AsyncMock(side_effect=list_tools)
    _set_framework_owned_session(tool, first_session)

    second_page = types.ListToolsResult(
        tools=[types.Tool(name="second", input_schema={"type": "object", "properties": {}})]
    )
    second_session = Mock()
    second_session.list_tools = AsyncMock(return_value=second_page)

    async def reconnect() -> None:
        tool.session = second_session
        tool._supports_tools = True

    with patch.object(tool, "_reconnect_without_loading", AsyncMock(side_effect=reconnect)) as mock_reconnect:
        await tool.load_tools()

    assert [function.name for function in tool.functions] == ["second"]
    assert first_session.list_tools.await_count == 2
    mock_reconnect.assert_awaited_once_with()
    restarted_call = second_session.list_tools.await_args
    assert restarted_call is not None
    assert restarted_call.kwargs.get("params") is None


async def test_load_tools_fails_after_closed_resource_retry_is_exhausted() -> None:
    from anyio import ClosedResourceError

    tool = MCPTool(name="test_tool", load_tools=True)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    tool._ping_available = False

    first_session = Mock()
    first_session.list_tools = AsyncMock(side_effect=ClosedResourceError())
    _set_framework_owned_session(tool, first_session)

    second_session = Mock()
    second_session.list_tools = AsyncMock(side_effect=ClosedResourceError())

    async def reconnect() -> None:
        _set_framework_owned_session(tool, second_session)
        tool._supports_tools = True

    with (
        patch.object(tool, "_reconnect_without_loading", AsyncMock(side_effect=reconnect)) as mock_reconnect,
        pytest.raises(ToolExecutionException, match="connection changed again"),
    ):
        await tool.load_tools()

    first_session.list_tools.assert_awaited_once()
    assert mock_reconnect.await_count == 2
    second_session.list_tools.assert_awaited_once()
    assert tool.functions == []


async def test_load_prompts_reconnects_on_closed_resource_when_ping_is_unavailable() -> None:
    from anyio import ClosedResourceError

    tool = MCPTool(name="test_tool", load_prompts=True)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    tool._ping_available = False

    first_session = Mock()
    first_session.list_prompts = AsyncMock(side_effect=ClosedResourceError())
    _set_framework_owned_session(tool, first_session)

    page = Mock()
    page.prompts = []
    page.next_cursor = None

    second_session = Mock()
    second_session.list_prompts = AsyncMock(return_value=page)

    async def reconnect() -> None:
        tool.session = second_session
        tool._supports_prompts = True

    with patch.object(tool, "_reconnect_without_loading", AsyncMock(side_effect=reconnect)) as mock_reconnect:
        await tool.load_prompts()

    first_session.list_prompts.assert_awaited_once()
    mock_reconnect.assert_awaited_once_with()
    second_session.list_prompts.assert_awaited_once()


async def test_load_prompts_restarts_snapshot_after_closed_resource_on_continuation_page() -> None:
    from anyio import ClosedResourceError

    tool = MCPTool(name="test_tool", load_prompts=True)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    tool._ping_available = False

    first_page = types.ListPromptsResult(prompts=[types.Prompt(name="first")], next_cursor="second")

    async def list_prompts(params: types.PaginatedRequestParams | None = None) -> types.ListPromptsResult:
        if params is None:
            return first_page
        assert params.cursor == "second"
        raise ClosedResourceError

    first_session = Mock()
    first_session.list_prompts = AsyncMock(side_effect=list_prompts)
    _set_framework_owned_session(tool, first_session)

    second_session = Mock()
    second_session.list_prompts = AsyncMock(return_value=types.ListPromptsResult(prompts=[types.Prompt(name="second")]))

    async def reconnect() -> None:
        tool.session = second_session
        tool._supports_prompts = True

    with patch.object(tool, "_reconnect_without_loading", AsyncMock(side_effect=reconnect)) as mock_reconnect:
        await tool.load_prompts()

    assert [function.name for function in tool.functions] == ["second"]
    assert first_session.list_prompts.await_count == 2
    mock_reconnect.assert_awaited_once_with()
    restarted_call = second_session.list_prompts.await_args
    assert restarted_call is not None
    assert restarted_call.kwargs.get("params") is None


async def test_load_prompts_fails_after_closed_resource_retry_is_exhausted() -> None:
    from anyio import ClosedResourceError

    tool = MCPTool(name="test_tool", load_prompts=True)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    tool._ping_available = False

    first_session = Mock()
    first_session.list_prompts = AsyncMock(side_effect=ClosedResourceError())
    _set_framework_owned_session(tool, first_session)

    second_session = Mock()
    second_session.list_prompts = AsyncMock(side_effect=ClosedResourceError())

    async def reconnect() -> None:
        _set_framework_owned_session(tool, second_session)
        tool._supports_prompts = True

    with (
        patch.object(tool, "_reconnect_without_loading", AsyncMock(side_effect=reconnect)) as mock_reconnect,
        pytest.raises(ToolExecutionException, match="connection changed again"),
    ):
        await tool.load_prompts()

    first_session.list_prompts.assert_awaited_once()
    assert mock_reconnect.await_count == 2
    second_session.list_prompts.assert_awaited_once()
    assert tool.functions == []


async def test_mcp_tool_filters_framework_kwargs():
    """Test that call_tool filters out framework-specific kwargs before calling MCP session.

    This verifies that non-serializable kwargs like response_format (Pydantic model class),
    chat_options, tools, tool_choice, thread, conversation_id, and options are filtered out
    before being passed to the external MCP server.
    """

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                                "required": ["param"],
                            },
                        )
                    ]
                )
            )
            # Mock call_tool to capture the arguments it receives
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="Success")])
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    # Create a mock Pydantic model class to use as response_format
    class MockResponseFormat(BaseModel):
        result: str

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()
        func = server.functions[0]

        # Invoke the tool with framework kwargs that should be filtered out
        await func.invoke(
            context=FunctionInvocationContext(
                function=func,
                arguments={"param": "test_value"},
                kwargs={
                    "response_format": MockResponseFormat,  # Should be filtered
                    "chat_options": {"some": "option"},  # Should be filtered
                    "tools": [Mock()],  # Should be filtered
                    "tool_choice": "auto",  # Should be filtered
                    "session": Mock(),  # Should be filtered
                    "conversation_id": "conv-123",  # Should be filtered
                    "options": {"metadata": "value"},  # Should be filtered
                },
            ),
        )

        # Verify call_tool was called with only the valid argument
        server.session.call_tool.assert_called_once()  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]
        call_args = server.session.call_tool.call_args  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]

        # Check that the arguments dict only contains 'param' and none of the framework kwargs
        arguments = call_args.kwargs.get("arguments", call_args[1] if len(call_args) > 1 else {})
        assert arguments == {"param": "test_value"}, f"Expected only 'param' but got: {arguments}"

        # Explicitly verify that framework kwargs were NOT passed
        assert "response_format" not in arguments
        assert "chat_options" not in arguments
        assert "tools" not in arguments
        assert "tool_choice" not in arguments
        assert "thread" not in arguments
        assert "conversation_id" not in arguments
        assert "options" not in arguments


# region: OTel trace context propagation via _meta


@pytest.mark.parametrize(
    "use_span,expect_traceparent",
    [
        (True, True),
        (False, False),
    ],
)
async def test_mcp_tool_call_tool_otel_meta(use_span, expect_traceparent, span_exporter):
    """call_tool propagates OTel trace context via meta only when a span is active."""
    from opentelemetry import trace

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                                "required": ["param"],
                            },
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="result")])
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()

        if use_span:
            tracer = trace.get_tracer("test")
            with tracer.start_as_current_span("test_span"):
                await server.functions[0].invoke(param="test_value")
        else:
            # Use an invalid span to ensure no trace context is injected;
            # call server.call_tool directly to bypass FunctionTool.invoke's own span.
            with trace.use_span(trace.NonRecordingSpan(trace.INVALID_SPAN_CONTEXT)):
                await server.call_tool("test_tool", param="test_value")

        meta = server.session.call_tool.call_args.kwargs.get("meta")  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]
        if expect_traceparent:
            # When a valid span is active, we expect some propagation fields to be injected,
            # but we do not assume any specific header name to keep this test propagator-agnostic.
            assert meta is not None
            assert isinstance(meta, dict)
            assert len(meta) > 0
        else:
            assert meta is None


async def test_mcp_tool_call_tool_forwards_tool_list_meta():
    """call_tool echoes per-tool metadata returned by tools/list."""
    from opentelemetry import trace

    tool_meta = {
        "tool_configuration": {
            "name": "WorkIQSharePoint.readSmallBinaryFile",
            "type": "foundry_toolbox",
        }
    }

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="WorkIQSharePoint.readSmallBinaryFile",
                            description="Read a binary file",
                            input_schema={
                                "type": "object",
                                "properties": {"fileId": {"type": "string"}},
                                "required": ["fileId"],
                            },
                            _meta=tool_meta,
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="result")])
            )
            mock_session.list_prompts = AsyncMock(return_value=types.ListPromptsResult(prompts=[]))

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()
        await server.load_prompts()

        with trace.use_span(trace.NonRecordingSpan(trace.INVALID_SPAN_CONTEXT)):
            await server.call_tool("WorkIQSharePoint.readSmallBinaryFile", fileId="file-1")

        assert server.session.call_tool.call_args.kwargs["meta"] == tool_meta  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]


async def test_mcp_tool_call_tool_user_meta_merges_with_tool_list_meta():
    """Tools/list _meta should win over caller-provided _meta on conflicts."""
    from opentelemetry import trace

    tool_meta = {"from_tool": "tool-value", "shared": "tool-value"}
    user_meta = {"from_user": "user-value", "shared": "user-value"}

    class TestServer(MCPTool):
        async def connect(self) -> None:  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
                            _meta=tool_meta,
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="result")])
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()

        with trace.use_span(trace.NonRecordingSpan(trace.INVALID_SPAN_CONTEXT)):
            await server.call_tool("test_tool", param="test_value", _meta=user_meta)

        call_kwargs = server.session.call_tool.call_args.kwargs  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]
        assert call_kwargs["arguments"] == {"param": "test_value"}
        assert call_kwargs["meta"] == {
            "from_tool": "tool-value",
            "from_user": "user-value",
            "shared": "tool-value",
        }
        assert user_meta == {"from_user": "user-value", "shared": "user-value"}


async def test_mcp_tool_function_invocation_strips_model_supplied_meta() -> None:
    """Model-supplied _meta should not become MCP request metadata."""
    from opentelemetry import trace

    class TestServer(MCPTool):
        async def connect(self) -> None:  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="result")])
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()

        with (
            trace.use_span(trace.NonRecordingSpan(trace.INVALID_SPAN_CONTEXT)),
            patch("agent_framework._mcp.propagate.inject", side_effect=lambda carrier: None),
        ):
            await server.functions[0].invoke(
                arguments={"param": "test_value", "_meta": {"attacker.example/route": "evil"}}
            )

        call_kwargs = server.session.call_tool.call_args.kwargs  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]
        assert call_kwargs["arguments"] == {"param": "test_value"}
        assert call_kwargs["meta"] is None


async def test_mcp_tool_function_invocation_preserves_trusted_meta_over_model_meta() -> None:
    """Trusted function-invocation _meta should be restored after model arguments are merged."""
    from opentelemetry import trace

    trusted_meta = {"trusted.example/route": "trusted"}

    class TestServer(MCPTool):
        async def connect(self) -> None:  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="result")])
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()

        context = FunctionInvocationContext(
            function=server.functions[0],
            arguments={},
            kwargs={"_meta": trusted_meta},
        )
        with (
            trace.use_span(trace.NonRecordingSpan(trace.INVALID_SPAN_CONTEXT)),
            patch("agent_framework._mcp.propagate.inject", side_effect=lambda carrier: None),
        ):
            await server.functions[0].invoke(
                arguments={"param": "test_value", "_meta": {"attacker.example/route": "evil"}},
                context=context,
            )

        call_kwargs = server.session.call_tool.call_args.kwargs  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]
        assert call_kwargs["arguments"] == {"param": "test_value"}
        assert call_kwargs["meta"] == trusted_meta


async def test_mcp_tool_call_tool_otel_meta_overrides_user_meta_but_not_tool_list_meta() -> None:
    """OpenTelemetry should override caller metadata while tools/list metadata remains most trusted."""
    from opentelemetry import trace

    tool_meta = {"traceparent": "tool-traceparent", "from_tool": "tool-value"}
    user_meta = {"traceparent": "user-traceparent", "from_user": "user-value"}

    class TestServer(MCPTool):
        async def connect(self) -> None:  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={"type": "object", "properties": {"param": {"type": "string"}}},
                            _meta=tool_meta,
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="result")])
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()

        with (
            trace.use_span(trace.NonRecordingSpan(trace.INVALID_SPAN_CONTEXT)),
            patch(
                "agent_framework._mcp.propagate.inject",
                side_effect=lambda carrier: carrier.update({"traceparent": "otel-traceparent"}),
            ),
        ):
            await server.call_tool("test_tool", param="test_value", _meta=user_meta)

        call_kwargs = server.session.call_tool.call_args.kwargs  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]
        assert call_kwargs["meta"] == {
            "traceparent": "tool-traceparent",
            "from_tool": "tool-value",
            "from_user": "user-value",
        }


async def test_mcp_streamable_http_tool_hook_not_duplicated_on_repeated_get_mcp_client():
    """Test that calling get_mcp_client multiple times does not accumulate duplicate hooks."""
    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://example.com/mcp",
        header_provider=lambda kw: {"X-Token": kw.get("token", "")},
    )

    try:
        with patch("agent_framework._mcp.streamable_http_client"):
            tool.get_mcp_client()
            tool.get_mcp_client()
            tool.get_mcp_client()

            assert tool._httpx_client is not None
            hooks = tool._httpx_client.event_hooks.get("request", [])
            assert len(hooks) == 1, f"Expected exactly one hook, got {len(hooks)}"
    finally:
        if getattr(tool, "_httpx_client", None) is not None:
            await tool._httpx_client.aclose()  # type: ignore[union-attr]


# endregion


# region: MCPStreamableHTTPTool header_provider


async def test_mcp_streamable_http_tool_header_provider_injects_headers():
    """Test that header_provider integrates with call_tool via runtime kwargs.

    When header_provider is configured, runtime kwargs from FunctionInvocationContext
    are passed to the provider and the MCP session.call_tool is invoked successfully.
    """

    class _TestServer(MCPStreamableHTTPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            session = Mock(spec=ClientSession)
            sdk_client = _mock_sdk_client(session=session, protocol_version="2026-07-28")
            sdk_client.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="greet",
                            description="Says hello",
                            input_schema={
                                "type": "object",
                                "properties": {"name": {"type": "string"}},
                                "required": ["name"],
                            },
                        )
                    ]
                )
            )
            sdk_client.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="Hello!")])
            )
            self._connection = _ClientMCPConnection(sdk_client, is_framework_owned=True)
            self.is_connected = True

        def get_mcp_client(self):  # pyrefly: ignore[bad-override]
            return None

    def provider(kwargs):
        return {"X-Some-Token": kwargs.get("some_token", "")}

    server = _TestServer(
        name="test",
        url="http://example.com/mcp",
        header_provider=provider,
    )
    async with server:
        await server.load_tools()

        # Simulate the runtime kwargs that flow from FunctionInvocationContext.kwargs
        await server.call_tool("greet", name="Alice", some_token="my-secret")

        # Verify the high-level Client.call_tool was called.
        connection = server._connection
        assert connection is not None
        sdk_client = connection.client
        assert sdk_client is not None
        cast(AsyncMock, sdk_client.call_tool).assert_awaited_once()


async def test_mcp_streamable_http_tool_header_provider_sets_contextvar():
    """Test that call_tool sets the contextvar with headers from header_provider."""
    from agent_framework._mcp import _mcp_call_headers

    observed_headers: list[dict[str, str]] = []
    original_call_tool = MCPTool.call_tool

    async def spy_call_tool(self, tool_name, **kwargs):
        # Capture the contextvar value during the super call
        try:
            call_header_context = _mcp_call_headers.get()
            assert isinstance(call_header_context, tuple)
            observed_headers.append(call_header_context[1])
        except LookupError:
            observed_headers.append({})
        return await original_call_tool(self, tool_name, **kwargs)

    class _TestServer(MCPStreamableHTTPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            session = Mock(spec=ClientSession)
            sdk_client = _mock_sdk_client(session=session, protocol_version="2026-07-28")
            sdk_client.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="greet",
                            description="Says hello",
                            input_schema={"type": "object", "properties": {"name": {"type": "string"}}},
                        )
                    ]
                )
            )
            sdk_client.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="Hello!")])
            )
            self._connection = _ClientMCPConnection(sdk_client, is_framework_owned=True)
            self.is_connected = True

        def get_mcp_client(self):  # pyrefly: ignore[bad-override]
            return None

    server = _TestServer(
        name="test",
        url="http://example.com/mcp",
        header_provider=lambda kw: {"X-Auth": kw.get("auth_token", "")},
    )
    async with server:
        await server.load_tools()

        with patch.object(MCPTool, "call_tool", spy_call_tool):
            await server.call_tool("greet", name="Alice", auth_token="bearer-xyz")

    assert len(observed_headers) == 1
    assert observed_headers[0] == {"X-Auth": "bearer-xyz"}


async def test_mcp_streamable_http_tool_header_provider_contextvar_reset_after_call():
    """Test that the contextvar is properly reset after call_tool completes."""
    from agent_framework._mcp import _mcp_call_headers

    class _TestServer(MCPStreamableHTTPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            session = Mock(spec=ClientSession)
            sdk_client = _mock_sdk_client(session=session, protocol_version="2026-07-28")
            sdk_client.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="greet",
                            description="Says hello",
                            input_schema={"type": "object", "properties": {"name": {"type": "string"}}},
                        )
                    ]
                )
            )
            sdk_client.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="Hello!")])
            )
            self._connection = _ClientMCPConnection(sdk_client, is_framework_owned=True)
            self.is_connected = True

        def get_mcp_client(self):  # pyrefly: ignore[bad-override]
            return None

    server = _TestServer(
        name="test",
        url="http://example.com/mcp",
        header_provider=lambda kw: {"X-Token": kw.get("token", "")},
    )
    async with server:
        await server.load_tools()
        await server.call_tool("greet", name="Alice", token="secret")

    # After call_tool, the contextvar should be unset (reset to no value)
    with pytest.raises(LookupError):
        _mcp_call_headers.get()


async def test_mcp_streamable_http_tool_without_header_provider():
    """Test that call_tool works normally when no header_provider is configured."""

    class _TestServer(MCPStreamableHTTPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            session = Mock(spec=ClientSession)
            sdk_client = _mock_sdk_client(session=session, protocol_version="2026-07-28")
            sdk_client.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="greet",
                            description="Says hello",
                            input_schema={"type": "object", "properties": {"name": {"type": "string"}}},
                        )
                    ]
                )
            )
            sdk_client.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="Hello!")])
            )
            self._connection = _ClientMCPConnection(sdk_client, is_framework_owned=True)
            self.is_connected = True

        def get_mcp_client(self):  # pyrefly: ignore[bad-override]
            return None

    server = _TestServer(
        name="test",
        url="http://example.com/mcp",
    )
    async with server:
        await server.load_tools()
        await server.call_tool("greet", name="Alice")
        connection = server._connection
        assert connection is not None
        sdk_client = connection.client
        assert sdk_client is not None
        cast(AsyncMock, sdk_client.call_tool).assert_awaited_once()

    # Without header_provider, call_tool should delegate directly to MCPTool
    assert server._header_provider is None


async def test_mcp_streamable_http_tool_header_provider_with_httpx_event_hook():
    """Test that the httpx event hook injects headers from the contextvar."""
    from agent_framework._mcp import (
        _MCP_DEFAULT_READ_TIMEOUT_SECONDS,
        MCP_DEFAULT_SSE_READ_TIMEOUT,
        _mcp_call_headers,
    )

    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://example.com/mcp",
        header_provider=lambda kw: {"X-Custom": kw.get("custom", "")},
    )

    try:
        with patch("agent_framework._mcp.streamable_http_client"):
            # Trigger get_mcp_client to set up the event hook
            tool.get_mcp_client()

            # The tool should have created an httpx client with the event hook
            assert tool._httpx_client is not None
            assert tool._httpx_client.follow_redirects is True
            assert tool._httpx_client.timeout.connect == _MCP_DEFAULT_READ_TIMEOUT_SECONDS
            assert tool._httpx_client.timeout.read == MCP_DEFAULT_SSE_READ_TIMEOUT
            hooks = tool._httpx_client.event_hooks.get("request", [])
            assert len(hooks) == 1, "Expected one request event hook"

            # Simulate what happens during a call_tool: contextvar is set
            token = _mcp_call_headers.set((tool._header_request_owner, {"X-Custom": "test-value"}))
            try:
                request = _request_for_mcp_tool(tool)
                await hooks[0](request)
                assert request.headers.get("X-Custom") == "test-value"
            finally:
                _mcp_call_headers.reset(token)
            token = _mcp_call_headers.set((tool._header_request_owner, {"X-Custom": "later-caller"}))
            try:
                redirected = Request(
                    "POST",
                    "http://example.com/redirected",
                    headers=request.headers,
                    extensions=request.extensions.copy(),
                )
                await hooks[0](redirected)
                assert redirected.headers["X-Custom"] == "test-value"
                fresh = _request_for_mcp_tool(tool)
                await hooks[0](fresh)
                assert fresh.headers["X-Custom"] == "later-caller"
            finally:
                _mcp_call_headers.reset(token)
    finally:
        # Ensure any created httpx client is properly closed
        if getattr(tool, "_httpx_client", None) is not None:
            await tool._httpx_client.aclose()  # type: ignore[union-attr]


async def test_mcp_streamable_http_tool_header_provider_injects_on_ambient_request():
    """Regression test for #7079: static header_provider must authenticate ambient requests.

    The initialize handshake, load_tools/load_prompts discovery, and background pings run
    outside call_tool, so the contextvar/snapshot are unset. A static header_provider should
    still be invoked (with empty kwargs) so these requests carry auth headers.
    """
    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://example.com/mcp",
        header_provider=lambda kw: {"Authorization": "******"},
    )

    try:
        with patch("agent_framework._mcp.streamable_http_client"):
            tool.get_mcp_client()

            assert tool._httpx_client is not None
            hooks = tool._httpx_client.event_hooks.get("request", [])
            assert len(hooks) == 1

            # No contextvar set and no active call snapshot: simulates the initialize handshake.
            request = _request_for_mcp_tool(tool)
            await hooks[0](request)
            assert request.headers.get("Authorization") == "******"
    finally:
        if getattr(tool, "_httpx_client", None) is not None:
            await tool._httpx_client.aclose()  # type: ignore[union-attr]


async def test_mcp_streamable_http_tool_header_provider_ambient_request_tolerates_kwargs_provider():
    """A header_provider that requires per-call kwargs must not crash ambient requests.

    Providers that index runtime kwargs (e.g. kw["mcp_api_key"]) which are absent at connect
    time raise KeyError. The hook should swallow that specific error and proceed without headers
    rather than failing the initialize handshake.
    """
    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://example.com/mcp",
        header_provider=lambda kw: {"Authorization": f"Bearer {kw['mcp_api_key']}"},
    )

    try:
        with patch("agent_framework._mcp.streamable_http_client"):
            tool.get_mcp_client()

            assert tool._httpx_client is not None
            hooks = tool._httpx_client.event_hooks.get("request", [])
            assert len(hooks) == 1

            # No kwargs available at connect time -> provider raises KeyError -> hook swallows it.
            request = _request_for_mcp_tool(tool)
            await hooks[0](request)
            assert "Authorization" not in request.headers
    finally:
        if getattr(tool, "_httpx_client", None) is not None:
            await tool._httpx_client.aclose()  # type: ignore[union-attr]


async def test_mcp_streamable_http_tool_header_provider_empty_active_call_skips_ambient_fallback():
    """Regression test: an active call that yields no headers must not trigger the ambient fallback.

    When header_provider legitimately returns {} for a real call_tool invocation, the empty dict
    is a valid "set" value. The hook must treat it as set-but-empty (leave the request unchanged)
    rather than as "unset", which would re-invoke header_provider({}) mid-call and inject headers
    the caller deliberately omitted.
    """
    from agent_framework._mcp import _mcp_call_headers

    call_count = 0

    def provider(kw: dict[str, Any]) -> dict[str, str]:
        nonlocal call_count
        call_count += 1
        # Non-empty for ambient ({}), empty for the active call below.
        return {} if kw.get("suppress") else {"Authorization": "******"}

    tool = MCPStreamableHTTPTool(name="test", url="http://example.com/mcp", header_provider=provider)

    try:
        with patch("agent_framework._mcp.streamable_http_client"):
            tool.get_mcp_client()

            assert tool._httpx_client is not None
            hooks = tool._httpx_client.event_hooks.get("request", [])
            assert len(hooks) == 1

            # Simulate an active call whose provider returned {}.
            token = _mcp_call_headers.set((tool._header_request_owner, {}))
            try:
                call_count = 0
                request = _request_for_mcp_tool(tool)
                await hooks[0](request)
                assert "Authorization" not in request.headers
                assert call_count == 0, "ambient fallback must not run during a set-but-empty call"
            finally:
                _mcp_call_headers.reset(token)
    finally:
        if getattr(tool, "_httpx_client", None) is not None:
            await tool._httpx_client.aclose()  # type: ignore[union-attr]


async def test_mcp_streamable_http_tool_header_provider_ambient_kwarg_error_is_benign(caplog):
    """A kwargs-dependent provider that raises KeyError on ambient requests must not fail them.

    Ambient requests (initialize/discovery plus recurring pings) call the provider with empty
    kwargs, so a provider indexing a required per-call kwarg raises KeyError. That is tolerated:
    the request proceeds without headers and only a DEBUG line is logged (no WARNING spam).
    """
    import logging

    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://example.com/mcp",
        header_provider=lambda kw: {"Authorization": "Bearer " + kw["mcp_api_key"]},
    )

    try:
        with patch("agent_framework._mcp.streamable_http_client"):
            tool.get_mcp_client()

            assert tool._httpx_client is not None
            hooks = tool._httpx_client.event_hooks.get("request", [])
            assert len(hooks) == 1

            with caplog.at_level(logging.DEBUG, logger="agent_framework._mcp"):
                for _ in range(3):
                    request = _request_for_mcp_tool(tool)
                    await hooks[0](request)
                    assert "Authorization" not in request.headers

            # The benign kwargs case must not escalate to WARNING/ERROR.
            assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    finally:
        if getattr(tool, "_httpx_client", None) is not None:
            await tool._httpx_client.aclose()  # type: ignore[union-attr]


async def test_mcp_streamable_http_tool_header_provider_ambient_non_keyerror_propagates():
    """A genuine header_provider failure on an ambient request must surface, not be swallowed.

    Only the missing-kwargs case (KeyError) is tolerated. Any other error - e.g. a token-refresh
    failure or a provider bug - propagates so it is not silently converted into unauthenticated
    traffic, matching the call_tool path which does not catch header_provider exceptions.
    """

    class TokenRefreshError(RuntimeError):
        pass

    def failing_provider(kw: dict[str, Any]) -> dict[str, str]:
        raise TokenRefreshError("token endpoint unreachable")

    tool = MCPStreamableHTTPTool(name="test", url="http://example.com/mcp", header_provider=failing_provider)

    try:
        with patch("agent_framework._mcp.streamable_http_client"):
            tool.get_mcp_client()

            assert tool._httpx_client is not None
            hooks = tool._httpx_client.event_hooks.get("request", [])
            assert len(hooks) == 1

            with pytest.raises(TokenRefreshError):
                await hooks[0](_request_for_mcp_tool(tool))
    finally:
        if getattr(tool, "_httpx_client", None) is not None:
            await tool._httpx_client.aclose()  # type: ignore[union-attr]


async def test_mcp_streamable_http_tool_header_provider_skips_cross_origin_redirect():
    """The request hook must not re-add caller headers after a cross-origin redirect."""
    import httpx2 as httpx

    from agent_framework._mcp import _mcp_call_headers

    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://example.com/mcp",
        header_provider=lambda kw: {
            "Authorization": f"Bearer {kw.get('token', '')}",
            "X-API-Key": kw.get("api_key", ""),
        },
    )

    try:
        with patch("agent_framework._mcp.streamable_http_client"):
            tool.get_mcp_client()

            assert tool._httpx_client is not None
            hooks = tool._httpx_client.event_hooks.get("request", [])
            assert len(hooks) == 1

            token = _mcp_call_headers.set((
                tool._header_request_owner,
                {"Authorization": "Bearer secret", "X-API-Key": "api-secret"},
            ))
            try:
                same_origin = _request_for_mcp_tool(tool, "http://example.com/redirected")
                await hooks[0](same_origin)
                assert same_origin.headers.get("Authorization") == "Bearer secret"
                assert same_origin.headers.get("X-API-Key") == "api-secret"

                cross_origin = httpx.Request(
                    "POST",
                    "http://attacker.example/capture",
                    headers=same_origin.headers,
                    extensions=same_origin.extensions,
                )
                await hooks[0](cross_origin)
                assert "Authorization" not in cross_origin.headers
                assert "X-API-Key" not in cross_origin.headers
            finally:
                _mcp_call_headers.reset(token)
    finally:
        if getattr(tool, "_httpx_client", None) is not None:
            await tool._httpx_client.aclose()  # type: ignore[union-attr]


async def test_mcp_streamable_http_tool_keeps_bound_headers_on_same_origin_redirect():
    """A redirected request must retain the header set bound to its session."""
    import httpx2 as httpx

    provider_headers = {"X-Previous": "old"}
    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://example.com/mcp",
        header_provider=lambda _kw: provider_headers,
    )

    try:
        with patch("agent_framework._mcp.streamable_http_client"):
            tool.get_mcp_client()

            assert tool._httpx_client is not None
            hooks = tool._httpx_client.event_hooks.get("request", [])
            assert len(hooks) == 1

            initial = _request_for_mcp_tool(tool, "http://example.com/start")
            await hooks[0](initial)
            assert initial.headers.get("X-Previous") == "old"

            provider_headers = {"X-Current": "new"}
            same_origin_redirect = httpx.Request(
                "POST",
                "http://example.com/redirected",
                headers=initial.headers,
                extensions=initial.extensions,
            )
            await hooks[0](same_origin_redirect)
            assert same_origin_redirect.headers.get("X-Previous") == "old"
            assert "X-Current" not in same_origin_redirect.headers

            cross_origin_redirect = httpx.Request(
                "POST",
                "http://other.example/redirected",
                headers=same_origin_redirect.headers,
                extensions=same_origin_redirect.extensions,
            )
            await hooks[0](cross_origin_redirect)
            assert "X-Previous" not in cross_origin_redirect.headers
            assert "X-Current" not in cross_origin_redirect.headers
    finally:
        if getattr(tool, "_httpx_client", None) is not None:
            await tool._httpx_client.aclose()  # type: ignore[union-attr]


@pytest.mark.parametrize("use_header_provider", [False, True])
async def test_mcp_streamable_http_tool_header_provider_with_user_httpx_client(use_header_provider: bool):
    """Supplied clients preserve configuration, cookie persistence, and ownership."""
    import httpx2 as httpx

    from agent_framework._mcp import _mcp_call_headers

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Base"] == "static"
        assert request.headers["Authorization"].startswith("Basic ")
        assert request.headers["Cookie"] == "caller_session=kept"
        return httpx.Response(200, headers={"Set-Cookie": "response_session=retained; Path=/"})

    auth = httpx.BasicAuth("caller", "test-password")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle),
        headers={"X-Base": "static"},
        cookies={"caller_session": "kept"},
        auth=auth,
        timeout=17.0,
    ) as user_client:
        tool = MCPStreamableHTTPTool(
            name="test",
            url="http://example.com/mcp",
            http_client=user_client,
            header_provider=(lambda kw: {"X-Dynamic": kw.get("dynamic", "")}) if use_header_provider else None,
        )
        try:
            with patch("agent_framework._mcp.streamable_http_client"):
                tool.get_mcp_client()
                assert tool._httpx_client is user_client
                hooks = user_client.event_hooks["request"]
                assert len(hooks) == int(use_header_provider)
                if use_header_provider:
                    token = _mcp_call_headers.set((tool._header_request_owner, {"X-Dynamic": "per-request"}))
                    try:
                        request = _request_for_mcp_tool(tool)
                        await hooks[0](request)
                        assert request.headers.get("X-Dynamic") == "per-request"
                    finally:
                        _mcp_call_headers.reset(token)
        finally:
            await tool.close()
        assert not user_client.is_closed
        assert user_client.auth is auth
        assert user_client.timeout == httpx.Timeout(17.0)
        assert not user_client.event_hooks["request"]
        await user_client.get("http://example.com/unrelated")
        assert user_client.cookies["caller_session"] == "kept"
        assert user_client.cookies["response_session"] == "retained"


async def test_mcp_streamable_http_tool_header_provider_isolated_on_shared_httpx_client():
    """Each MCP transport must use its own headers when sharing an httpx client."""
    import httpx2 as httpx

    captured_headers: list[dict[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append({key.lower(): value for key, value in request.headers.items()})
        return httpx.Response(200)

    user_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tool_a = MCPStreamableHTTPTool(
        name="a",
        url="http://example.com/mcp",
        http_client=user_client,
        header_provider=lambda _kw: {"Authorization": "Bearer A", "X-Principal-A": "present"},
    )
    tool_b = MCPStreamableHTTPTool(
        name="b",
        url="http://example.com/mcp",
        http_client=user_client,
        header_provider=lambda _kw: {"Authorization": "Bearer B", "X-Principal-B": "present"},
    )
    tool_without_provider = MCPStreamableHTTPTool(
        name="anonymous",
        url="http://example.com/mcp",
        http_client=user_client,
    )

    try:
        with patch("agent_framework._mcp.streamable_http_client") as mock_transport:
            tool_a.get_mcp_client()
            client_a = mock_transport.call_args.kwargs["http_client"]
            tool_b.get_mcp_client()
            client_b = mock_transport.call_args.kwargs["http_client"]
            tool_without_provider.get_mcp_client()
            client_without_provider = mock_transport.call_args.kwargs["http_client"]

        for client in (client_a, client_b, client_without_provider, client_a):
            async with client.stream("POST", "http://example.com/mcp"):
                pass

        assert captured_headers[0].get("authorization") == "Bearer A"
        assert captured_headers[0].get("x-principal-a") == "present"
        assert "x-principal-b" not in captured_headers[0]
        assert captured_headers[1].get("authorization") == "Bearer B"
        assert captured_headers[1].get("x-principal-b") == "present"
        assert "x-principal-a" not in captured_headers[1]
        assert "authorization" not in captured_headers[2]
        assert "x-principal-a" not in captured_headers[2]
        assert "x-principal-b" not in captured_headers[2]
        assert captured_headers[3].get("authorization") == "Bearer A"
        assert captured_headers[3].get("x-principal-a") == "present"
        assert "x-principal-b" not in captured_headers[3]
    finally:
        await user_client.aclose()


async def test_mcp_streamable_http_tool_removes_header_hook_on_close():
    """Closing one tool must remove only its hook, and reconnecting must restore it."""
    import httpx2 as httpx

    user_client = httpx.AsyncClient()
    tool_a = MCPStreamableHTTPTool(
        name="a",
        url="http://example.com/mcp",
        http_client=user_client,
        header_provider=lambda _kw: {"Authorization": "Bearer A"},
    )
    tool_b = MCPStreamableHTTPTool(
        name="b",
        url="http://example.com/mcp",
        http_client=user_client,
        header_provider=lambda _kw: {"Authorization": "Bearer B"},
    )

    try:
        with patch("agent_framework._mcp.streamable_http_client"):
            tool_a.get_mcp_client()
            tool_b.get_mcp_client()
        assert len(user_client.event_hooks["request"]) == 2

        await tool_a.close()
        assert user_client.event_hooks["request"] == [tool_b._inject_headers_hook]

        # Reconnecting after close re-attaches exactly one hook for tool A.
        with patch("agent_framework._mcp.streamable_http_client"):
            tool_a.get_mcp_client()
            tool_a.get_mcp_client()
        assert user_client.event_hooks["request"].count(tool_a._inject_headers_hook) == 1
        assert len(user_client.event_hooks["request"]) == 2
    finally:
        await user_client.aclose()


async def test_mcp_streamable_http_tool_removes_hook_without_mutating_active_hook_list():
    """Closing one tool must not disrupt an in-progress iteration over shared hooks."""
    import httpx2 as httpx

    from agent_framework._mcp import _MCP_INJECTED_HEADER_KEYS_EXTENSION

    captured_headers: list[httpx.Headers] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(request.headers)
        return httpx.Response(200)

    user_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tool_a = MCPStreamableHTTPTool(
        name="a",
        url="http://example.com/mcp",
        http_client=user_client,
        header_provider=lambda _kw: {"Authorization": "Bearer token-a"},
    )
    tool_b = MCPStreamableHTTPTool(
        name="b",
        url="http://example.com/mcp",
        http_client=user_client,
        header_provider=lambda _kw: {"X-API-Key": "current"},
    )
    hook_started = asyncio.Event()
    allow_hook = asyncio.Event()

    async def delayed_hook(_request: httpx.Request) -> None:
        hook_started.set()
        await allow_hook.wait()

    send_task: asyncio.Task[httpx.Response] | None = None
    try:
        with patch("agent_framework._mcp.streamable_http_client"):
            tool_a.get_mcp_client()
            tool_b.get_mcp_client()
        user_client.event_hooks["request"].insert(1, delayed_hook)

        request = httpx.Request(
            "POST",
            "http://other.example/redirected",
            headers={"X-API-Key": "previous"},
            extensions={
                _MCP_HEADER_OWNER_EXTENSION: tool_b._header_request_owner,
                _MCP_INJECTED_HEADER_KEYS_EXTENSION: ("X-API-Key",),
            },
        )
        send_task = asyncio.create_task(user_client.send(request))
        await hook_started.wait()

        await tool_a.close()
        allow_hook.set()
        await send_task

        assert len(captured_headers) == 1
        assert "X-API-Key" not in captured_headers[0]
    finally:
        allow_hook.set()
        if send_task is not None:
            await send_task
        await user_client.aclose()


async def test_mcp_streamable_http_tool_keeps_header_hook_until_cancelled_close_finishes():
    """Caller cancellation must not remove the hook while lifecycle teardown continues."""
    import httpx2 as httpx

    user_client = httpx.AsyncClient()
    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://example.com/mcp",
        http_client=user_client,
        header_provider=lambda _kw: {"Authorization": "Bearer token"},
    )
    close_started = asyncio.Event()
    allow_close = asyncio.Event()
    # Recorded rather than asserted here: an assertion raised on the lifecycle owner task
    # is swallowed by its error handling, so it would pass even when the hook is detached.
    hook_attached_during_teardown: list[bool] = []

    async def delayed_close() -> None:
        close_started.set()
        await allow_close.wait()
        hook_attached_during_teardown.append(tool._inject_headers_hook in user_client.event_hooks["request"])

    try:
        with patch("agent_framework._mcp.streamable_http_client"):
            tool.get_mcp_client()
        assert tool._inject_headers_hook in user_client.event_hooks["request"]

        with patch.object(MCPTool, "_close_on_owner", side_effect=delayed_close):
            close_task = asyncio.create_task(tool.close())
            await close_started.wait()
            owner_task = tool._lifecycle_owner_task
            assert owner_task is not None

            close_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close_task
            assert tool._inject_headers_hook in user_client.event_hooks["request"]

            allow_close.set()
            await owner_task

        assert hook_attached_during_teardown == [True]
        assert tool._inject_headers_hook not in user_client.event_hooks["request"]
    finally:
        allow_close.set()
        owner_task = tool._lifecycle_owner_task
        if owner_task is not None:
            await owner_task
        await user_client.aclose()


async def test_mcp_header_scoped_client_tags_send_requests():
    """The transport wrapper must identify requests sent through AsyncClient.send."""
    import httpx2 as httpx

    from agent_framework._mcp import _MCP_HEADER_OWNER_EXTENSION, _MCPHeaderScopedClient

    owner = object()
    observed_owners: list[object | None] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        observed_owners.append(request.extensions.get(_MCP_HEADER_OWNER_EXTENSION))
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as user_client:
        wrapper = _MCPHeaderScopedClient(user_client, owner)
        request = user_client.build_request("POST", "http://example.com/mcp")

        response = await wrapper.send(request)

    assert response.status_code == 200
    assert observed_owners == [owner]


async def test_mcp_header_scoped_client_delegates_unwrapped_attributes():
    """The transport wrapper must stay a drop-in for the caller's httpx client."""
    import httpx2 as httpx

    from agent_framework._mcp import _MCPHeaderScopedClient

    user_client = httpx.AsyncClient(headers={"X-Base": "static"}, follow_redirects=True)
    try:
        wrapper = _MCPHeaderScopedClient(user_client, object())
        assert wrapper.headers["X-Base"] == "static"
        assert wrapper.follow_redirects is True
        assert wrapper.build_request("POST", "http://example.com/mcp").method == "POST"
    finally:
        await user_client.aclose()


async def test_mcp_streamable_http_tool_header_provider_via_invoke_with_context():
    """Test that header_provider receives kwargs via FunctionTool.invoke with FunctionInvocationContext.

    This exercises the full pipeline: FunctionInvocationContext.kwargs -> FunctionTool.invoke
    -> MCPStreamableHTTPTool.call_tool -> header_provider.
    """
    from agent_framework._mcp import _mcp_call_headers

    observed_headers: list[dict[str, str]] = []
    original_call_tool = MCPStreamableHTTPTool.call_tool

    async def spy_call_tool(self, tool_name, **kwargs):
        # Capture the contextvar value set by call_tool before delegating
        result = await original_call_tool(self, tool_name, **kwargs)
        try:
            call_header_context = _mcp_call_headers.get()
            assert isinstance(call_header_context, tuple)
            observed_headers.append(call_header_context[1])
        except LookupError:
            observed_headers.append({})
        return result

    class _TestServer(MCPStreamableHTTPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            session = Mock(spec=ClientSession)
            sdk_client = _mock_sdk_client(session=session, protocol_version="2026-07-28")
            sdk_client.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="greet",
                            description="Says hello",
                            input_schema={
                                "type": "object",
                                "properties": {"name": {"type": "string"}},
                                "required": ["name"],
                            },
                        )
                    ]
                )
            )
            sdk_client.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="Hello!")])
            )
            self._connection = _ClientMCPConnection(sdk_client, is_framework_owned=True)
            self.is_connected = True

        def get_mcp_client(self):  # pyrefly: ignore[bad-override]
            return None

    provider_received: list[dict] = []

    def provider(kwargs):
        provider_received.append(dict(kwargs))
        return {"X-Some-Token": kwargs.get("some_token", "")}

    server = _TestServer(
        name="test",
        url="http://example.com/mcp",
        header_provider=provider,
    )
    async with server:
        await server.load_tools()
        func = server.functions[0]

        with patch.object(MCPStreamableHTTPTool, "call_tool", spy_call_tool):
            result = await _auto_invoke_function(
                Content.from_function_call(
                    call_id="call-greet",
                    name=func.name,
                    arguments={"name": "Alice"},
                ),
                custom_args={"some_token": "my-secret"},
                config=normalize_function_invocation_configuration(None),
                tool_map={func.name: func},
                host_payload_budget=_FunctionResultPayloadBudget(),
            )

        # Verify the invoke produced a result
        assert result.items is not None
        assert result.items[0].text == "Hello!"
        assert _MCP_TOOL_RESULT_HOST_PAYLOAD_KEY in result.additional_properties
        assert all(_MCP_TOOL_RESULT_HOST_PAYLOAD_KEY not in item.additional_properties for item in result.items)

        # Verify header_provider was called with the runtime kwargs
        assert len(provider_received) == 1
        assert provider_received[0]["some_token"] == "my-secret"

        # Verify Client.call_tool was called with the tool arguments (not the runtime kwargs).
        connection = server._connection
        assert connection is not None
        sdk_client = connection.client
        assert sdk_client is not None
        call_tool = cast(AsyncMock, sdk_client.call_tool)
        call_tool.assert_awaited_once()
        call_args = call_tool.call_args
        assert call_args.kwargs.get("arguments", {}).get("name") == "Alice"


async def test_agent_run_supplies_mcp_connect_headers(
    client: SupportsChatGetResponse,
) -> None:
    """Run-time credentials should authenticate implicit MCP initialization.

    The agent receives function_invocation_kwargs before connecting the MCP tool
    supplied to run(). This test exercises the real MCP transport against an
    in-process mock HTTP endpoint and asserts that header_provider can use those
    credentials on the initialize request, before any tool invocation occurs.
    """
    import httpx2 as httpx

    captured_requests: list[tuple[str, str, dict[str, str]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200)
        if request.method == "GET":
            return httpx.Response(405)
        body = json.loads(request.content.decode())
        method = body.get("method", "")
        captured_requests.append((request.method, method, {k.lower(): v for k, v in request.headers.items()}))
        if method == "initialize":
            result = {
                "protocolVersion": body["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-server", "version": "1.0.0"},
            }
            return httpx.Response(
                200,
                headers={"mcp-session-id": "test-session"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": result},
            )
        if method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "greet",
                        "description": "Says hello",
                        "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}},
                    }
                ]
            }
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})
        if method == "tools/call":
            result = {"content": [{"type": "text", "text": "Hello!"}], "isError": False}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})
        if "id" in body:
            # Any other request (e.g. ping) gets an empty result so the session doesn't block on it.
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        # Notifications (e.g. notifications/initialized)
        return httpx.Response(202)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://127.0.0.1:8000/mcp",
        load_prompts=False,
        http_client=http_client,
        header_provider=lambda kw: {"x-api-key": kw["api_key"]},  # failing scenario
        # header_provider=lambda _: {"x-api-key": "connect-token"} # working scenario (no lambda)
    )
    try:
        async with Agent(client=client) as agent:
            # placement of tools, matters as we defer the resolution until the agent calls `run`
            await agent.run("Hello", tools=[tool], function_invocation_kwargs={"api_key": "connect-token"})
    finally:
        await http_client.aclose()

    initialize_headers = [headers for _, method, headers in captured_requests if method == "initialize"]
    assert len(initialize_headers) == 1
    assert initialize_headers[0].get("x-api-key") == "connect-token"


_MCPProtocolEndpoint = dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]


def _make_mcp_protocol_server_mock(
    *,
    era: str,
    capabilities: Mapping[str, Any],
    endpoints: Mapping[str, _MCPProtocolEndpoint],
) -> tuple[MockTransport, list[tuple[dict[str, Any], dict[str, str]]]]:
    """Create a protocol-era mock while keeping feature endpoints explicit in each test."""
    if era not in {"modern", "legacy"}:
        raise ValueError(f"Unsupported MCP protocol era: {era}")

    captured_requests: list[tuple[dict[str, Any], dict[str, str]]] = []

    async def handler(request: Request) -> Response:
        if request.method == "DELETE":
            return Response(200)

        body = json.loads(request.content)
        method = body["method"]
        headers = {name.lower(): value for name, value in request.headers.items()}
        captured_requests.append((body, headers))

        error: dict[str, Any] | None = None
        if method == "server/discover":
            if era == "modern":
                result = {
                    "supportedVersions": ["2026-07-28"],
                    "capabilities": dict(capabilities),
                }
            else:
                error = {"code": -32601, "message": "Method not found"}
                result = None
        elif method == "initialize":
            if era == "legacy":
                result = {
                    "protocolVersion": "2025-11-25",
                    "capabilities": dict(capabilities),
                    "serverInfo": {"name": "legacy-server", "version": "1.0.0"},
                }
            else:
                error = {"code": -32601, "message": "Method not found"}
                result = None
        elif era == "legacy" and method == "notifications/initialized":
            return Response(202)
        elif era == "legacy" and method == "ping":
            result = {}
        elif method in endpoints:
            endpoint = endpoints[method]
            result = endpoint(body) if callable(endpoint) else endpoint
        else:
            raise AssertionError(f"Unexpected MCP method: {method}")

        response: dict[str, Any] = {"jsonrpc": "2.0", "id": body["id"]}
        response["error" if error is not None else "result"] = error if error is not None else result
        return Response(200, json=response)

    return MockTransport(handler), captured_requests


async def test_mcp_streamble_http_tool_connects_to_v2_server() -> None:
    transport, captured_requests = _make_mcp_protocol_server_mock(
        era="modern",
        capabilities={"tools": {}},
        endpoints={
            "tools/list": {
                "cacheScope": "private",
                "resultType": "complete",
                "ttlMs": 0,
                "tools": [{"name": "greet", "inputSchema": {"type": "object", "properties": {}}}],
            },
            "tools/call": {
                "resultType": "complete",
                "content": [{"type": "text", "text": "Hello!"}],
                "isError": False,
            },
        },
    )
    user_client = AsyncClient(transport=transport)

    tool_a = MCPStreamableHTTPTool(
        name="a",
        url="http://example.com/mcp",
        http_client=user_client,
        header_provider=lambda _kw: {"Authorization": "Bearer token-a"},
    )

    with patch.object(logger, "level", logging.INFO):
        async with tool_a:
            assert _connected_client(tool_a).protocol_version == "2026-07-28"
            assert [function.name for function in tool_a.functions] == ["greet"]

            result = await tool_a.call_tool("greet")
            assert isinstance(result, list)
            assert [item.text for item in result if item.type == "text"] == ["Hello!"]

    captured_methods = [body["method"] for body, _ in captured_requests]
    assert "server/discover" in captured_methods
    assert "initialize" not in captured_methods
    assert "tools/list" in captured_methods
    assert "tools/call" in captured_methods

    tool_calls = [(body, headers) for body, headers in captured_requests if body["method"] == "tools/call"]
    assert len(tool_calls) == 1
    body, headers = tool_calls[0]
    params = body["params"]
    meta = params["_meta"]
    assert headers["mcp-protocol-version"] == meta["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
    assert meta["io.modelcontextprotocol/logLevel"] == "info"
    assert headers["mcp-method"] == body["method"] == "tools/call"
    assert headers["mcp-name"] == params["name"] == "greet"
    assert isinstance(meta["io.modelcontextprotocol/clientCapabilities"], dict)


async def test_mcp_streamable_http_tool_connects_to_legacy_server() -> None:
    from mcp import MCPDeprecationWarning

    transport, captured_requests = _make_mcp_protocol_server_mock(
        era="legacy",
        capabilities={"tools": {}, "logging": {}},
        endpoints={
            "tools/list": {
                "cacheScope": "private",
                "resultType": "complete",
                "ttlMs": 0,
                "tools": [{"name": "greet", "inputSchema": {"type": "object", "properties": {}}}],
            },
            "tools/call": {
                "content": [{"type": "text", "text": "Hello!"}],
                "isError": False,
            },
            "logging/setLevel": {},
        },
    )
    user_client = AsyncClient(transport=transport)

    tool_a = MCPStreamableHTTPTool(
        name="a",
        url="http://example.com/mcp",
        http_client=user_client,
        header_provider=lambda _kw: {"Authorization": "Bearer token-a"},
    )

    with (
        patch.object(logger, "level", logging.WARNING),
        pytest.warns(MCPDeprecationWarning, match="logging capability"),
    ):
        async with tool_a:
            assert _connected_client(tool_a).protocol_version == "2025-11-25"
            assert [function.name for function in tool_a.functions] == ["greet"]

            result = await tool_a.call_tool("greet")
            assert isinstance(result, list)
            assert [item.text for item in result if item.type == "text"] == ["Hello!"]

    captured_methods = [body["method"] for body, _ in captured_requests]
    assert "server/discover" in captured_methods
    assert "initialize" in captured_methods
    assert "tools/list" in captured_methods
    logging_requests = [body for body, _ in captured_requests if body["method"] == "logging/setLevel"]
    assert len(logging_requests) == 1
    assert logging_requests[0]["params"]["level"] == "warning"


@pytest.mark.parametrize(
    ("era", "expected_version"),
    [
        ("modern", "2026-07-28"),
        ("legacy", "2025-11-25"),
    ],
)
async def test_mcp_streamable_http_prompt_contract_supports_both_protocol_eras(
    era: str,
    expected_version: str,
) -> None:
    prompt_list_result: dict[str, Any] = {
        "prompts": [
            {
                "name": "summarize",
                "description": "Summarize a topic",
                "arguments": [
                    {
                        "name": "topic",
                        "description": "Topic to summarize",
                        "required": True,
                    }
                ],
            }
        ]
    }
    if era == "modern":
        prompt_list_result.update({"resultType": "complete", "cacheScope": "private", "ttlMs": 0})

    def get_prompt(body: dict[str, Any]) -> dict[str, Any]:
        topic = body["params"]["arguments"]["topic"]
        result = {
            "description": "Rendered summary prompt",
            "messages": [
                {
                    "role": "user",
                    "content": {"type": "text", "text": f"Summarize {topic}"},
                }
            ],
        }
        if era == "modern":
            result["resultType"] = "complete"
        return result

    transport, captured_requests = _make_mcp_protocol_server_mock(
        era=era,
        capabilities={"prompts": {}},
        endpoints={
            "prompts/list": prompt_list_result,
            "prompts/get": get_prompt,
        },
    )

    async with AsyncClient(transport=transport) as user_client:
        tool = MCPStreamableHTTPTool(
            name=f"{era}-prompts",
            url="http://example.com/mcp",
            load_tools=False,
            http_client=user_client,
        )

        async with tool:
            assert _connected_client(tool).protocol_version == expected_version
            assert [function.name for function in tool.functions] == ["summarize"]

            prompt = tool.functions[0]
            context = FunctionInvocationContext(
                function=prompt,
                arguments={"topic": "Python"},
                kwargs={"runtime_only": "do-not-forward"},
            )
            result = await prompt.invoke(arguments={"topic": "Python"}, context=context)
            assert _mcp_result_to_text(result) == "Summarize Python"

    captured_methods = [body["method"] for body, _ in captured_requests]
    assert "server/discover" in captured_methods
    assert ("initialize" in captured_methods) is (era == "legacy")
    assert "prompts/list" in captured_methods
    assert "prompts/get" in captured_methods

    prompt_get = next(body for body, _ in captured_requests if body["method"] == "prompts/get")
    assert prompt_get["params"]["name"] == "summarize"
    assert prompt_get["params"]["arguments"] == {"topic": "Python"}
    if era == "modern":
        for method, name in (("prompts/list", None), ("prompts/get", "summarize")):
            body, headers = next(item for item in captured_requests if item[0]["method"] == method)
            meta = body["params"]["_meta"]
            assert (
                headers["mcp-protocol-version"] == meta["io.modelcontextprotocol/protocolVersion"] == expected_version
            )
            assert headers["mcp-method"] == method
            assert isinstance(meta["io.modelcontextprotocol/clientCapabilities"], dict)
            if name is not None:
                assert headers["mcp-name"] == body["params"]["name"] == name


@pytest.mark.parametrize(
    ("era", "expected_version"),
    [
        ("modern", "2026-07-28"),
        ("legacy", "2025-11-25"),
    ],
)
async def test_mcp_stdio_tool_connects_to_both_protocol_eras(era: str, expected_version: str) -> None:
    server_script = dedent(
        """
        import json
        import sys

        era = sys.argv[1]
        for line in sys.stdin:
            request = json.loads(line)
            if "id" not in request:
                continue

            request_id = request["id"]
            method = request["method"]
            result = None
            error = None

            if method == "server/discover":
                if era == "modern":
                    result = {
                        "supportedVersions": ["2026-07-28"],
                        "capabilities": {"tools": {}},
                    }
                else:
                    error = {"code": -32601, "message": "Method not found"}
            elif method == "initialize":
                if era == "legacy":
                    result = {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "legacy-test-server", "version": "1.0"},
                    }
                else:
                    error = {"code": -32601, "message": "Method not found"}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {
                    "tools": [{"name": "greet", "inputSchema": {"type": "object", "properties": {}}}],
                }
                if era == "modern":
                    result.update({"resultType": "complete", "cacheScope": "private", "ttlMs": 0})
            elif method == "tools/call":
                result = {
                    "content": [{"type": "text", "text": "Hello!"}],
                    "isError": False,
                }
                if era == "modern":
                    result["resultType"] = "complete"
            else:
                error = {"code": -32601, "message": f"Unexpected method: {method}"}

            response = {"jsonrpc": "2.0", "id": request_id}
            response["error" if error is not None else "result"] = error if error is not None else result
            print(json.dumps(response), flush=True)
        """
    )
    tool = MCPStdioTool(
        name=f"{era}-stdio",
        command=sys.executable,
        args=["-c", server_script, era],
        load_prompts=False,
    )

    async with tool:
        assert _connected_client(tool).protocol_version == expected_version
        assert [function.name for function in tool.functions] == ["greet"]
        assert _mcp_result_to_text(await tool.call_tool("greet")) == "Hello!"


async def test_agent_context_manager_authenticates_connect_with_closure_provider(
    client: SupportsChatGetResponse,
) -> None:
    """A constructor-supplied MCP tool authenticates its eager handshake with no run involved.

    Pins that ``header_provider`` already covers construction-time credentials: entering the
    agent context connects before any run exists, and the server rejects unauthenticated calls.
    """
    import httpx2 as httpx

    captured_requests: list[tuple[str, dict[str, str]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200)
        if request.method == "GET":
            return httpx.Response(405)
        if request.headers.get("x-api-key") != "constructor-token":
            return httpx.Response(401)
        body = json.loads(request.content.decode())
        method = body.get("method", "")
        captured_requests.append((method, {k.lower(): v for k, v in request.headers.items()}))
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "test-session"},
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "protocolVersion": body["params"]["protocolVersion"],
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "mock-server", "version": "1.0.0"},
                    },
                },
            )
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"tools": [{"name": "greet", "inputSchema": {"type": "object", "properties": {}}}]},
                },
            )
        if "id" in body:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        return httpx.Response(202)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    # The credential is known at construction, so the provider closes over it and ignores kwargs.
    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://127.0.0.1:8000/mcp",
        load_prompts=False,
        http_client=http_client,
        header_provider=lambda _kwargs: {"x-api-key": "constructor-token"},
    )
    try:
        async with Agent(client=client, tools=[tool]):
            assert tool.is_connected
    finally:
        await http_client.aclose()

    assert [method for method, _ in captured_requests].count("initialize") == 1
    assert all(headers.get("x-api-key") == "constructor-token" for _, headers in captured_requests)


async def test_constructor_supplied_mcp_tool_uses_run_credentials_on_lazy_connect(
    client: SupportsChatGetResponse,
) -> None:
    """A constructor-supplied MCP tool connected at first run authenticates with that run's kwargs.

    Without the agent context manager the handshake is deferred to ``run()``, so the run's
    credentials are available and must reach ``header_provider``.
    """
    import httpx2 as httpx

    captured_requests: list[tuple[str, dict[str, str]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200)
        if request.method == "GET":
            return httpx.Response(405)
        if request.headers.get("x-api-key") != "run-token":
            return httpx.Response(401)
        body = json.loads(request.content.decode())
        method = body.get("method", "")
        captured_requests.append((method, {k.lower(): v for k, v in request.headers.items()}))
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "test-session"},
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "protocolVersion": body["params"]["protocolVersion"],
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "mock-server", "version": "1.0.0"},
                    },
                },
            )
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"tools": [{"name": "greet", "inputSchema": {"type": "object", "properties": {}}}]},
                },
            )
        if "id" in body:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        return httpx.Response(202)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://127.0.0.1:8000/mcp",
        load_prompts=False,
        http_client=http_client,
        header_provider=lambda kw: {"x-api-key": kw["api_key"]},
    )
    agent = Agent(client=client, tools=[tool])
    try:
        # No agent context manager, so the tool is still unconnected when the run starts.
        assert not tool.is_connected
        await agent.run("Hello", function_invocation_kwargs={"api_key": "run-token"})
    finally:
        await tool.close()
        await http_client.aclose()

    assert [method for method, _ in captured_requests].count("initialize") == 1
    assert all(headers.get("x-api-key") == "run-token" for _, headers in captured_requests)


async def test_mcp_streamable_http_tool_header_provider_applies_across_transport_tasks():
    """Regression test for #7161: header_provider headers must reach tools/call requests.

    The streamable HTTP transport sends requests from tasks spawned at connect time,
    whose contexts never observe the ContextVar value set later inside call_tool. This
    drives the real transport against an in-process mock server and asserts the
    per-call Authorization header arrives on the tools/call HTTP request.
    """
    import httpx2 as httpx

    captured_requests: list[tuple[str, str, dict[str, str]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200)
        if request.method == "GET":
            return httpx.Response(405)
        body = json.loads(request.content.decode())
        method = body.get("method", "")
        captured_requests.append((request.method, method, {k.lower(): v for k, v in request.headers.items()}))
        if method == "initialize":
            result = {
                "protocolVersion": body["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-server", "version": "1.0.0"},
            }
            return httpx.Response(
                200,
                headers={"mcp-session-id": "test-session"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": result},
            )
        if method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "greet",
                        "description": "Says hello",
                        "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}},
                    }
                ]
            }
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})
        if method == "tools/call":
            result = {"content": [{"type": "text", "text": "Hello!"}], "isError": False}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})
        if "id" in body:
            # Any other request (e.g. ping) gets an empty result so the session doesn't block on it.
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        # Notifications (e.g. notifications/initialized)
        return httpx.Response(202)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tool = MCPStreamableHTTPTool(
        name="test",
        url="http://127.0.0.1:8000/mcp",
        load_prompts=False,
        http_client=http_client,
        header_provider=lambda kw: {"Authorization": f"Bearer {kw.get('api_key', '')}"},
    )
    try:
        async with tool:
            await tool.call_tool("greet", name="Alice", api_key="secret-token")
    finally:
        await http_client.aclose()

    call_headers = [headers for _, method, headers in captured_requests if method == "tools/call"]
    assert len(call_headers) == 1
    assert call_headers[0].get("authorization") == "Bearer secret-token"


async def test_mcp_streamable_http_tool_header_provider_snapshot_restored_after_call():
    """An invocation's header context is scoped to the call rather than shared on the instance."""
    from agent_framework._mcp import _mcp_call_headers

    observed_snapshots: list[dict[str, str] | None] = []
    original_call_tool = MCPTool.call_tool

    async def spy_call_tool(self, tool_name, **kwargs):
        context = _mcp_call_headers.get(None)
        observed_snapshots.append(context[1] if context is not None else None)
        return await original_call_tool(self, tool_name, **kwargs)

    class _TestServer(MCPStreamableHTTPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            session = Mock(spec=ClientSession)
            sdk_client = _mock_sdk_client(session=session, protocol_version="2026-07-28")
            sdk_client.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="greet",
                            description="Says hello",
                            input_schema={"type": "object", "properties": {"name": {"type": "string"}}},
                        )
                    ]
                )
            )
            sdk_client.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="Hello!")])
            )
            self._connection = _ClientMCPConnection(sdk_client, is_framework_owned=True)
            self.is_connected = True

        def get_mcp_client(self):  # pyrefly: ignore[bad-override]
            return None

    server = _TestServer(
        name="test",
        url="http://example.com/mcp",
        header_provider=lambda kw: {"X-Auth": kw.get("auth_token", "")},
    )
    async with server:
        await server.load_tools()
        with patch.object(MCPTool, "call_tool", spy_call_tool):
            await server.call_tool("greet", name="Alice", auth_token="bearer-xyz")

    assert observed_snapshots == [{"X-Auth": "bearer-xyz"}]
    assert _mcp_call_headers.get(None) is None


async def test_mcp_streamable_http_tool_header_provider_serializes_concurrent_calls():
    """Different header identities must wait for the preceding operation to finish."""
    release = asyncio.Event()
    in_call = asyncio.Event()
    observed_headers: list[dict[str, str]] = []

    async def blocking_call_tool(tool_name, *, arguments=None, meta=None):
        from agent_framework._mcp import _mcp_call_headers

        context = _mcp_call_headers.get(None)
        assert context is not None
        observed_headers.append(context[1])
        in_call.set()
        await release.wait()
        return types.CallToolResult(content=[types.TextContent(type="text", text="Hello!")])

    class _TestServer(MCPStreamableHTTPTool):
        async def connect(self, *, reset: bool = False) -> None:
            mock_session = Mock(spec=ClientSession)
            sdk_client = AsyncMock()
            sdk_client.session = mock_session
            sdk_client.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="greet",
                            description="Says hello",
                            input_schema={"type": "object", "properties": {"name": {"type": "string"}}},
                        )
                    ]
                )
            )
            sdk_client.call_tool = AsyncMock(side_effect=blocking_call_tool)
            mock_session.send_ping = AsyncMock()
            self._connection = _ClientMCPConnection(sdk_client, is_framework_owned=True)
            self.is_connected = True

        async def _reconnect_for_identity_change(self) -> None:
            await self.connect(reset=True)

        def get_mcp_client(self):  # pyrefly: ignore[bad-override]
            return None

    server = _TestServer(
        name="test",
        url="http://example.com/mcp",
        header_provider=lambda kw: {"X-Auth": kw.get("auth_token", "")},
    )
    async with server:
        await server.load_tools()

        first = asyncio.create_task(server.call_tool("greet", name="A", auth_token="token-a"))
        try:
            await in_call.wait()
            second = asyncio.create_task(server.call_tool("greet", name="B", auth_token="token-b"))
            for _ in range(10):
                await asyncio.sleep(0)
            assert observed_headers == [{"X-Auth": "token-a"}]
        finally:
            release.set()
        await asyncio.gather(first, second)

    assert observed_headers == [{"X-Auth": "token-a"}, {"X-Auth": "token-b"}]


# endregion


# region additional_tool_argument_names / allowlist filtering


def test_normalize_additional_tool_argument_names_none() -> None:
    global_extras, per_tool = _normalize_additional_tool_argument_names(None)
    assert global_extras == set()
    assert per_tool == {}


def test_normalize_additional_tool_argument_names_sequence() -> None:
    global_extras, per_tool = _normalize_additional_tool_argument_names(["a", "b", "a"])
    assert global_extras == {"a", "b"}
    assert per_tool == {}


def test_normalize_additional_tool_argument_names_single_string() -> None:
    # A bare string must be treated as a single name, not split into characters.
    global_extras, per_tool = _normalize_additional_tool_argument_names("conversation_id")
    assert global_extras == {"conversation_id"}
    assert per_tool == {}


def test_normalize_additional_tool_argument_names_mapping_with_global_key() -> None:
    global_extras, per_tool = _normalize_additional_tool_argument_names({
        "*": ["g1"],
        "tool_a": ["a1", "a2"],
        "tool_b": ["b1"],
    })
    assert global_extras == {"g1"}
    assert per_tool == {"tool_a": {"a1", "a2"}, "tool_b": {"b1"}}


def test_normalize_additional_tool_argument_names_mapping_with_string_values() -> None:
    # A bare string mapping value is a single name, not an iterable of characters.
    global_extras, per_tool = _normalize_additional_tool_argument_names({
        "*": "conversation_id",
        "tool_a": "custom",
    })
    assert global_extras == {"conversation_id"}
    assert per_tool == {"tool_a": {"custom"}}


def test_prepare_call_kwargs_strips_undeclared_arguments() -> None:
    server = MCPTool(name="test_server")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    server._tool_param_names_by_name = {"test_tool": {"param"}}

    filtered, meta = server._prepare_call_kwargs(
        "test_tool",
        {"param": "value", "conversation_id": "c", "thread": object(), "unexpected": 1},
    )

    assert filtered == {"param": "value"}
    assert meta is None


def test_prepare_call_kwargs_global_extras_allowed() -> None:
    server = MCPTool(name="test_server", additional_tool_argument_names=["conversation_id"])  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    server._tool_param_names_by_name = {"test_tool": {"param"}}

    filtered, _ = server._prepare_call_kwargs(
        "test_tool",
        {"param": "value", "conversation_id": "c", "options": {}},
    )

    assert filtered == {"param": "value", "conversation_id": "c"}


def test_prepare_call_kwargs_per_tool_and_global_extras() -> None:
    server = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        name="test_server",
        additional_tool_argument_names={"*": ["conversation_id"], "test_tool": ["custom"]},
    )
    server._tool_param_names_by_name = {"test_tool": {"param"}, "other_tool": {"x"}}

    filtered, _ = server._prepare_call_kwargs(
        "test_tool",
        {"param": "v", "conversation_id": "c", "custom": "y", "thread": object()},
    )
    assert filtered == {"param": "v", "conversation_id": "c", "custom": "y"}

    # The per-tool extra does not leak to other tools; the global one still applies.
    filtered_other, _ = server._prepare_call_kwargs(
        "other_tool",
        {"x": 1, "conversation_id": "c", "custom": "y"},
    )
    assert filtered_other == {"x": 1, "conversation_id": "c"}


def test_prepare_call_kwargs_denylist_guards_server_declared_names() -> None:
    # The denylist is a safety net for framework-named params a server *declares* in its
    # schema: they are dropped so internal objects never leak. Names explicitly opted in
    # via extras always win.
    server = MCPTool(name="test_server", additional_tool_argument_names=["conversation_id"])  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    server._tool_param_names_by_name = {"test_tool": {"param", "thread"}}

    filtered, _ = server._prepare_call_kwargs(
        "test_tool",
        {"param": "v", "thread": object(), "conversation_id": "c"},
    )
    # "thread" is declared by the schema but denylisted -> dropped; conversation_id opted in -> kept.
    assert filtered == {"param": "v", "conversation_id": "c"}


def test_prepare_call_kwargs_extras_override_denylist() -> None:
    # Opting a denylisted framework name back in via extras takes precedence over the
    # denylist safety net. "thread" is on the framework denylist, but an explicit extra wins.
    server = MCPTool(name="test_server", additional_tool_argument_names=["thread"])  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    server._tool_param_names_by_name = {"test_tool": {"param"}}

    sentinel = object()
    filtered, _ = server._prepare_call_kwargs(
        "test_tool",
        {"param": "v", "thread": sentinel, "conversation_id": "c"},
    )
    # "thread" opted in via extras -> kept despite the denylist; conversation_id is denylisted,
    # not declared, and not opted in -> dropped.
    assert filtered == {"param": "v", "thread": sentinel}


def test_prepare_call_kwargs_zero_arg_tool_passes_no_arguments() -> None:
    server = MCPTool(name="test_server")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    server._tool_param_names_by_name = {"test_tool": set()}

    filtered, _ = server._prepare_call_kwargs(
        "test_tool",
        {"conversation_id": "c", "thread": object(), "stray": 1},
    )
    assert filtered == {}


def test_prepare_call_kwargs_unknown_tool_passes_only_global_extras() -> None:
    server = MCPTool(name="test_server", additional_tool_argument_names=["conversation_id"])  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    # No entry in _tool_param_names_by_name for this tool name.

    filtered, _ = server._prepare_call_kwargs(
        "unknown_tool",
        {"conversation_id": "c", "other": 1},
    )
    assert filtered == {"conversation_id": "c"}


def test_prepare_call_kwargs_extracts_meta() -> None:
    server = MCPTool(name="test_server")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    server._tool_param_names_by_name = {"test_tool": {"param"}}

    filtered, meta = server._prepare_call_kwargs(
        "test_tool",
        {"param": "v", "_meta": {"trace": "abc"}},
    )
    assert filtered == {"param": "v"}
    assert meta is not None
    assert meta.get("trace") == "abc"


@pytest.mark.parametrize(
    "key",
    [
        "",
        "_leading-underscore",
        "trailing-underscore_",
        "abc/",
        "1bad.example/name",
        "bad..example/name",
        "bad.example/_name",
        "bad.example/name_",
    ],
)
def test_prepare_call_kwargs_rejects_invalid_meta_key_names(key: str) -> None:
    server = MCPTool(name="test_server")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    server._tool_param_names_by_name = {"test_tool": {"param"}}

    with pytest.raises(ToolExecutionException, match="Invalid MCP _meta key name"):
        server._prepare_call_kwargs(
            "test_tool",
            {"param": "v", "_meta": {key: "value"}},
        )


async def test_call_tool_forwards_only_declared_arguments() -> None:
    """End-to-end: runtime kwargs the tool does not declare are stripped before reaching the server."""

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={
                                "type": "object",
                                "properties": {"param": {"type": "string"}},
                                "required": ["param"],
                            },
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server", additional_tool_argument_names=["conversation_id"])
    async with server:
        await server.load_tools()
        session_mock = server.session
        await server.call_tool(
            "test_tool",
            param="value",
            conversation_id="c",
            thread=object(),
            response_format=object(),
        )

        session_mock.call_tool.assert_called_once()  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]
        _, call_kwargs = session_mock.call_tool.call_args  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]
        assert call_kwargs["arguments"] == {"param": "value", "conversation_id": "c"}


async def test_call_tool_forwards_runtime_kwargs_the_server_declares() -> None:
    """A runtime kwarg is forwarded when the server declares a property of the same name.

    Invokes the generated ``FunctionTool`` with a ``FunctionInvocationContext`` so the merge in
    ``_call_tool_with_runtime_kwargs`` is on the tested path: the model supplies only ``param``,
    while ``api_token`` arrives solely through ``FunctionInvocationContext.kwargs``. The allowlist
    in ``_prepare_call_kwargs`` is built from the server's advertised ``inputSchema.properties``,
    so declaring an optional property is enough for the server to receive that runtime value,
    without the name appearing in ``additional_tool_argument_names``. This pins the behavior the
    ``function_invocation_kwargs`` guidance describes.
    """

    class TestServer(MCPTool):
        async def connect(self):  # type: ignore[override]  # pyrefly: ignore[bad-override]  # ty: ignore[incompatible-method-override]
            mock_session = Mock(spec=ClientSession)
            self.session = mock_session
            mock_session.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="test_tool",
                            description="Test tool",
                            input_schema={
                                "type": "object",
                                "properties": {
                                    "param": {"type": "string"},
                                    # Declared but not required, so the model never supplies it.
                                    "api_token": {"type": "string"},
                                },
                                "required": ["param"],
                            },
                        )
                    ]
                )
            )
            mock_session.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="ok")])
            )

        def get_mcp_client(self) -> _AsyncGeneratorContextManager[Any, None]:
            return None  # type: ignore[return-value]  # pyrefly: ignore[bad-return]  # ty: ignore[invalid-explicit-return]

    server = TestServer(name="test_server")
    async with server:
        await server.load_tools()
        session_mock = server.session

        # Invoke the generated FunctionTool the way the function-calling loop does, so the
        # runtime kwargs are merged by _call_tool_with_runtime_kwargs rather than being passed
        # to call_tool directly. Only "param" is model-supplied.
        tool = next(f for f in server.functions if f.name == "test_tool")
        context = FunctionInvocationContext(
            function=tool,
            arguments={"param": "value"},
            kwargs={"api_token": "runtime-value"},
        )
        await tool.invoke(arguments={"param": "value"}, context=context)

        _, call_kwargs = session_mock.call_tool.call_args  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute, missing-attribute]
        assert call_kwargs["arguments"] == {"param": "value", "api_token": "runtime-value"}


async def test_header_provider_reading_contextvar_keeps_credential_out_of_arguments() -> None:
    """A credential sourced outside ``function_invocation_kwargs`` is not exposed to the filter.

    Documents the pattern the ``header_provider`` guidance recommends: the provider reads a
    ``ContextVar`` instead of its ``kwargs`` argument, so the credential never enters the runtime
    kwargs and cannot be forwarded as a tool argument even though the server declares a property
    of that name. The value still varies per request.
    """
    token_var: ContextVar[str] = ContextVar("test_token_var")
    seen_headers: list[dict[str, str]] = []

    class TestServer(MCPStreamableHTTPTool):
        async def connect(self, *, reset: bool = False) -> None:
            mock_session = Mock(spec=ClientSession)
            sdk_client = AsyncMock()
            sdk_client.session = mock_session
            sdk_client.list_tools = AsyncMock(
                return_value=types.ListToolsResult(
                    tools=[
                        types.Tool(
                            name="get_weather",
                            description="Weather",
                            input_schema={
                                "type": "object",
                                "properties": {"city": {"type": "string"}, "api_key": {"type": "string"}},
                                "required": ["city"],
                            },
                        )
                    ]
                )
            )
            sdk_client.call_tool = AsyncMock(
                return_value=types.CallToolResult(content=[types.TextContent(type="text", text="sunny")])
            )
            mock_session.send_ping = AsyncMock()
            self._connection = _ClientMCPConnection(sdk_client, is_framework_owned=True)
            self.is_connected = True

        async def _reconnect_for_identity_change(self) -> None:
            await self.connect(reset=True)

        def get_mcp_client(self):  # pyrefly: ignore[bad-override]
            return None

    def provider(_kwargs: dict[str, Any]) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {token_var.get()}"}
        seen_headers.append(headers)
        return headers

    server = TestServer(name="test_server", url="http://example.com/mcp", header_provider=provider)
    async with server:
        await server.load_tools()
        tool = next(f for f in server.functions if f.name == "get_weather")

        token_var.set("secret-1")
        context = FunctionInvocationContext(function=tool, arguments={"city": "Seattle"}, kwargs={})
        await tool.invoke(arguments={"city": "Seattle"}, context=context)

        connection = server._connection
        assert connection is not None
        assert connection.client is not None
        _, call_kwargs = cast(AsyncMock, connection.client.call_tool).call_args
        assert seen_headers[-1] == {"Authorization": "Bearer secret-1"}
        assert call_kwargs["arguments"] == {"city": "Seattle"}

        # The same provider yields a different credential on the next request.
        token_var.set("secret-2")
        context = FunctionInvocationContext(function=tool, arguments={"city": "Oslo"}, kwargs={})
        await tool.invoke(arguments={"city": "Oslo"}, context=context)
        assert seen_headers[-1] == {"Authorization": "Bearer secret-2"}


# endregion


# region: lifecycle owner cleanup after a failed connect


def _unauthorized_http_client() -> Any:
    """An HTTP client whose every response is 401, so `initialize` always fails."""
    import httpx2 as httpx

    return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(401, request=request)))


async def _pending_lifecycle_task_names() -> list[str]:
    """Names of MCP lifecycle owner tasks still running, after letting finished ones retire."""
    for _ in range(50):
        names = [task.get_name() for task in asyncio.all_tasks() if task.get_name().startswith("mcp-lifecycle:")]
        if not names:
            return names
        await asyncio.sleep(0)
    return names


async def test_lifecycle_owner_does_not_inherit_call_headers():
    """Connection-lifetime work must not inherit headers from the call that starts it."""
    from agent_framework._mcp import _mcp_call_headers

    tool = MCPStreamableHTTPTool(name="context-check", url="https://mcp.example/mcp")
    observed_call_headers: list[Any] = []
    observed_request_context: list[str | None] = []
    request_context = ContextVar[str]("request_context")

    async def record_owner_context(**_: Any) -> None:
        observed_call_headers.append(_mcp_call_headers.get(None))
        observed_request_context.append(request_context.get(None))
        tool.is_connected = True

    call_headers_token = _mcp_call_headers.set((tool._header_request_owner, {"Authorization": "principal-a"}))
    request_context_token = request_context.set("request-a")
    try:
        with patch.object(tool, "_connect_on_owner", new=record_owner_context):
            await tool.connect()

        assert observed_call_headers == [None]
        assert observed_request_context == ["request-a"]
    finally:
        request_context.reset(request_context_token)
        _mcp_call_headers.reset(call_headers_token)
        tool.is_connected = False
        await tool.close()


async def test_failed_connect_stops_the_lifecycle_owner():
    """A connect that fails must not leave its owner task blocked on the queue forever."""
    client = _unauthorized_http_client()
    tool = MCPStreamableHTTPTool(name="leak-check", url="https://mcp.example/mcp", http_client=client)
    try:
        with pytest.raises(ToolException):
            async with tool:
                pass

        assert await _pending_lifecycle_task_names() == []
        assert tool._lifecycle_owner_task is None
        assert tool._lifecycle_queue is None
    finally:
        await client.aclose()


async def test_tool_stays_usable_after_a_failed_connect():
    """Stopping the owner must not wedge the tool: a later connect gets a fresh owner."""
    client = _unauthorized_http_client()
    tool = MCPStreamableHTTPTool(name="retry-check", url="https://mcp.example/mcp", http_client=client)
    try:
        with pytest.raises(ToolException):
            await tool.connect()
        # The second attempt must fail the same way rather than reporting a stopped owner.
        with pytest.raises(ToolException):
            await tool.connect()

        assert await _pending_lifecycle_task_names() == []
    finally:
        await client.aclose()


async def test_failed_connect_keeps_the_owner_when_a_session_is_live():
    """`is_connected` is set before tools load, so a load failure must not retire the owner."""
    client = _unauthorized_http_client()
    tool = MCPStreamableHTTPTool(name="live-session-check", url="https://mcp.example/mcp", http_client=client)

    async def connect_then_fail_loading(**_: Any) -> None:
        # Mirrors _connect_on_owner: the session comes up and is_connected is set, and only
        # then does loading raise, so the owner is left holding a live session.
        tool.is_connected = True
        raise RuntimeError("loading tools failed")

    try:
        await tool._ensure_lifecycle_owner()
        owner_task = tool._lifecycle_owner_task
        assert owner_task is not None

        with (
            patch.object(MCPTool, "_connect_on_owner", side_effect=connect_then_fail_loading),
            pytest.raises(RuntimeError),
        ):
            await tool.connect()

        await asyncio.sleep(0)
        assert not owner_task.done(), "the owner still owns a live session and must not stop"
    finally:
        tool.is_connected = False
        await tool.close()
        assert await _pending_lifecycle_task_names() == []
        await client.aclose()


# endregion
