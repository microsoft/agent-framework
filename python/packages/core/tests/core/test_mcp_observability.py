# Copyright (c) Microsoft. All rights reserved.

"""Tests for MCP client span instrumentation per OTel GenAI Semantic Conventions.

See: https://opentelemetry.io/docs/specs/semconv/gen-ai/mcp/#client
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from mcp import MCPError, types
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from agent_framework import MCPStdioTool, MCPStreamableHTTPTool
from agent_framework._mcp import MCPTool
from agent_framework.exceptions import ToolExecutionException
from agent_framework.observability import OtelAttr, create_mcp_client_span

# region helpers


def _make_connected_mcp_tool(
    name: str = "test-mcp",
    *,
    supports_tools: bool = True,
    supports_prompts: bool = True,
) -> MCPTool:
    """Create an MCPTool with a mocked session, ready for testing."""
    tool = MCPTool(name=name)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    tool.session = AsyncMock()
    tool._require_connection().is_framework_owned = True
    tool.is_connected = True
    tool._supports_tools = supports_tools
    tool._supports_prompts = supports_prompts
    tool.load_tools_flag = True
    tool.load_prompts_flag = True
    return tool


def _make_tool_list_result(
    tools: list[dict[str, Any]] | None = None,
) -> Mock:
    """Create a mock ListToolsResult."""
    if tools is None:
        tools = [{"name": "get-weather", "description": "Get weather", "inputSchema": {"type": "object"}}]
    result = Mock()
    result.tools = [
        types.Tool(name=t["name"], description=t.get("description", ""), input_schema=t.get("inputSchema", {}))
        for t in tools
    ]
    result.next_cursor = None
    return result


def _make_prompt_list_result(
    prompts: list[dict[str, Any]] | None = None,
) -> Mock:
    """Create a mock ListPromptsResult."""
    if prompts is None:
        prompts = [{"name": "analyze-code", "description": "Analyze code"}]
    result = Mock()
    result.prompts = [
        types.Prompt(name=p["name"], description=p.get("description", ""), arguments=None) for p in prompts
    ]
    result.next_cursor = None
    return result


def _make_call_tool_result(text: str = "result", is_error: bool = False) -> Mock:
    """Create a mock CallToolResult."""
    result = Mock()
    result.is_error = is_error
    result.content = [types.TextContent(type="text", text=text)]
    result.structured_content = None
    return result


def _make_get_prompt_result(text: str = "prompt result") -> types.GetPromptResult:
    """Create a mock GetPromptResult."""
    return types.GetPromptResult(
        description="test prompt",
        messages=[
            types.PromptMessage(
                role="user",
                content=types.TextContent(type="text", text=text),
            )
        ],
    )


def _assert_error_detail_policy(span: Any, private_error_detail: str, enable_sensitive_data: bool) -> None:
    assert span.status.status_code == StatusCode.ERROR
    assert (private_error_detail in (span.status.description or "")) is enable_sensitive_data
    exception_events = [event for event in span.events if event.name == "exception"]
    assert bool(exception_events) is enable_sensitive_data
    if enable_sensitive_data:
        assert private_error_detail in str(exception_events[0].attributes.get("exception.message"))


# endregion


# region client span error policy


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
def test_mcp_client_span_unhandled_exception_respects_sensitive_data(
    span_exporter: InMemorySpanExporter, enable_sensitive_data: bool
) -> None:
    """External MCP span callers should retain error classification without leaking details."""
    private_error_detail = "founder-secret-token"

    span_exporter.clear()
    with pytest.raises(RuntimeError, match="MCP operation failed"):  # noqa: SIM117
        # Keep these contexts nested so static analysis recognizes the following assertions as reachable.
        with create_mcp_client_span("test/operation"):
            raise RuntimeError(f"MCP operation failed: {private_error_detail}")

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.attributes is not None
    assert span.attributes[OtelAttr.ERROR_TYPE] == "RuntimeError"
    _assert_error_detail_policy(span, private_error_detail, enable_sensitive_data)


# endregion


# region initialize span


async def test_mcp_initialize_span(span_exporter: InMemorySpanExporter):
    """session.initialize() should produce an MCP CLIENT span named 'initialize'."""
    tool = MCPTool(name="test-server")  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

    mock_session_cls = AsyncMock()
    init_result = Mock()
    init_result.capabilities = None
    init_result.protocol_version = "2025-06-18"
    mock_session_cls.initialize = AsyncMock(return_value=init_result)

    # Create a mock transport context manager
    mock_transport = AsyncMock()
    mock_transport.__aenter__ = AsyncMock(return_value=(Mock(), Mock()))
    mock_transport.__aexit__ = AsyncMock(return_value=False)

    # Mock get_mcp_client and the session creation
    tool.session = None
    tool.load_tools_flag = False
    tool.load_prompts_flag = False

    span_exporter.clear()

    with pytest.MonkeyPatch.context() as m:
        m.setattr(tool, "get_mcp_client", lambda: mock_transport)

        async def patched_connect(
            self_: Any, *, reset: bool = False, load_configured: bool = True, reset_discovery: bool = False
        ) -> None:
            # Simulate _connect_on_owner: create initialize span and call session.initialize()
            from agent_framework._mcp import create_mcp_client_span
            from agent_framework.observability import OtelAttr

            with create_mcp_client_span("initialize", attributes=self_._mcp_base_span_attributes()) as init_span:
                result = await mock_session_cls.initialize()
                protocol_version = getattr(result, "protocol_version", None)
                if protocol_version:
                    init_span.set_attribute(OtelAttr.MCP_PROTOCOL_VERSION, protocol_version)

            self_.session = mock_session_cls
            self_.is_connected = True

        m.setattr(MCPTool, "_connect_on_owner", patched_connect)
        await tool.connect()

    mock_session_cls.initialize.assert_awaited_once()
    spans = span_exporter.get_finished_spans()
    init_spans = [s for s in spans if s.name == "initialize"]
    assert len(init_spans) == 1
    span = init_spans[0]
    assert span.kind == SpanKind.CLIENT
    assert span.attributes[OtelAttr.MCP_METHOD_NAME] == "initialize"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes.get(OtelAttr.MCP_PROTOCOL_VERSION) == "2025-06-18"  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]


# endregion


# region tools/list span


async def test_mcp_tools_list_span(span_exporter: InMemorySpanExporter):
    """session.list_tools() should produce an MCP CLIENT span named 'tools/list'."""
    tool = _make_connected_mcp_tool()
    tool.session.list_tools = AsyncMock(return_value=_make_tool_list_result())  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]

    span_exporter.clear()
    await tool.load_tools()

    spans = span_exporter.get_finished_spans()
    list_spans = [s for s in spans if s.name == "tools/list"]
    assert len(list_spans) == 1
    span = list_spans[0]
    assert span.kind == SpanKind.CLIENT
    assert span.attributes[OtelAttr.MCP_METHOD_NAME] == "tools/list"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


# endregion


# region prompts/list span


async def test_mcp_prompts_list_span(span_exporter: InMemorySpanExporter):
    """session.list_prompts() should produce an MCP CLIENT span named 'prompts/list'."""
    tool = _make_connected_mcp_tool()
    tool.session.list_prompts = AsyncMock(return_value=_make_prompt_list_result())  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]

    span_exporter.clear()
    await tool.load_prompts()

    spans = span_exporter.get_finished_spans()
    list_spans = [s for s in spans if s.name == "prompts/list"]
    assert len(list_spans) == 1
    span = list_spans[0]
    assert span.kind == SpanKind.CLIENT
    assert span.attributes[OtelAttr.MCP_METHOD_NAME] == "prompts/list"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


# endregion


# region tools/call span


async def test_mcp_tools_call_creates_client_span_when_no_parent(span_exporter: InMemorySpanExporter):
    """Direct call_tool() without FunctionTool wrapper creates new MCP CLIENT span."""
    tool = _make_connected_mcp_tool()
    tool.session.call_tool = AsyncMock(return_value=_make_call_tool_result("hello"))  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]

    span_exporter.clear()
    result = await tool.call_tool("get-weather", city="Seattle")

    assert result is not None
    spans = span_exporter.get_finished_spans()
    call_spans = [s for s in spans if "tools/call" in s.name]
    assert len(call_spans) == 1
    span = call_spans[0]
    assert span.kind == SpanKind.CLIENT
    assert span.name == "tools/call get-weather"
    assert span.attributes[OtelAttr.MCP_METHOD_NAME] == "tools/call"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_NAME] == "get-weather"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_mcp_tools_call_tool_error_sets_error_type(
    span_exporter: InMemorySpanExporter,
    enable_sensitive_data: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When CallToolResult.is_error is true, error.type should be 'tool_error' per MCP spec."""
    private_error_detail = "founder-secret-token"
    tool = _make_connected_mcp_tool()
    tool.session.call_tool = AsyncMock(  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]
        return_value=_make_call_tool_result(f"bad input: {private_error_detail}", is_error=True)
    )

    span_exporter.clear()
    with (
        caplog.at_level(logging.DEBUG, logger="agent_framework"),
        pytest.raises(ToolExecutionException) as exc_info,
    ):
        await tool.call_tool("get-weather", city="invalid")

    assert private_error_detail in str(exc_info.value)
    assert (private_error_detail in caplog.text) is enable_sensitive_data
    spans = span_exporter.get_finished_spans()
    call_spans = [s for s in spans if "tools/call" in s.name]
    assert len(call_spans) == 1
    span = call_spans[0]
    assert span.attributes.get(OtelAttr.ERROR_TYPE) == "tool_error"  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    _assert_error_detail_policy(span, private_error_detail, enable_sensitive_data)


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_mcp_tools_call_mcp_error_sets_error_type(
    span_exporter: InMemorySpanExporter,
    enable_sensitive_data: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When session.call_tool() raises MCPError, error.type should be the exception class name."""
    private_error_detail = "founder-secret-token"
    tool = _make_connected_mcp_tool()
    tool.session.call_tool = AsyncMock(  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]
        side_effect=MCPError(-32600, f"invalid request: {private_error_detail}")
    )

    span_exporter.clear()
    with (
        caplog.at_level(logging.DEBUG, logger="agent_framework"),
        pytest.raises(ToolExecutionException) as exc_info,
    ):
        await tool.call_tool("get-weather")

    assert private_error_detail in str(exc_info.value)
    assert (private_error_detail in caplog.text) is enable_sensitive_data
    spans = span_exporter.get_finished_spans()
    call_spans = [s for s in spans if "tools/call" in s.name]
    assert len(call_spans) == 1
    span = call_spans[0]
    assert span.attributes.get(OtelAttr.ERROR_TYPE) == "MCPError"  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    _assert_error_detail_policy(span, private_error_detail, enable_sensitive_data)


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_mcp_tools_call_unknown_outcome_log_respects_sensitive_data(
    span_exporter: InMemorySpanExporter,
    enable_sensitive_data: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An ambiguous connection loss keeps a redacted warning and the original span error type."""
    private_error_detail = "founder-secret-token"
    tool = _make_connected_mcp_tool()
    tool.session.call_tool = AsyncMock(  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]
        side_effect=[
            MCPError(-32000, f"session terminated: {private_error_detail}"),
            MCPError(-32000, f"session terminated: {private_error_detail}"),
        ]
    )
    tool._reconnect_without_loading = AsyncMock(return_value=None)  # type: ignore[method-assign]
    tool._tools_loaded = tool._prompts_loaded = True

    span_exporter.clear()
    with (
        caplog.at_level(logging.WARNING, logger="agent_framework._mcp"),
        pytest.raises(ToolExecutionException, match="outcome is unknown"),
    ):
        await tool.call_tool("get-weather")

    assert tool.session is not None
    assert getattr(tool.session.call_tool, "await_count", 0) == 1
    assert (private_error_detail in caplog.text) is enable_sensitive_data
    if not enable_sensitive_data:
        assert (
            "MCP tool call outcome is unknown after connection loss; the call was not retried (MCPError)."
            in caplog.text
        )
    call_spans = [span for span in span_exporter.get_finished_spans() if "tools/call" in span.name]
    assert len(call_spans) == 1
    assert call_spans[0].attributes.get(OtelAttr.ERROR_TYPE) == "MCPError"  # type: ignore[union-attr]  # ty: ignore[unresolved-attribute]
    _assert_error_detail_policy(call_spans[0], private_error_detail, enable_sensitive_data)


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_mcp_tools_list_error_respects_sensitive_data(
    span_exporter: InMemorySpanExporter, enable_sensitive_data: bool
) -> None:
    """tools/list errors should keep their type without exporting private details by default."""
    private_error_detail = "founder-secret-token"
    tool = _make_connected_mcp_tool()
    tool.session.list_tools = AsyncMock(  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]
        side_effect=RuntimeError(f"list failed: {private_error_detail}")
    )

    span_exporter.clear()
    with pytest.raises(RuntimeError, match="list failed"):
        await tool.load_tools()

    spans = span_exporter.get_finished_spans()
    list_spans = [span for span in spans if span.name == "tools/list"]
    assert len(list_spans) == 1
    span = list_spans[0]
    assert span.attributes.get(OtelAttr.ERROR_TYPE) == "RuntimeError"  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    _assert_error_detail_policy(span, private_error_detail, enable_sensitive_data)


# endregion


# region prompts/get span


async def test_mcp_prompts_get_creates_client_span(span_exporter: InMemorySpanExporter):
    """get_prompt() should always create a new MCP CLIENT span (not enrich execute_tool)."""
    tool = _make_connected_mcp_tool()
    tool.session.get_prompt = AsyncMock(return_value=_make_get_prompt_result("code analysis"))  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]

    span_exporter.clear()
    result = await tool.get_prompt("analyze-code", language="python")

    assert "code analysis" in result
    spans = span_exporter.get_finished_spans()
    prompt_spans = [s for s in spans if "prompts/get" in s.name]
    assert len(prompt_spans) == 1
    span = prompt_spans[0]
    assert span.kind == SpanKind.CLIENT
    assert span.name == "prompts/get analyze-code"
    assert span.attributes[OtelAttr.MCP_METHOD_NAME] == "prompts/get"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.PROMPT_NAME] == "analyze-code"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_mcp_prompts_get_mcp_error_sets_error_type(
    span_exporter: InMemorySpanExporter,
    enable_sensitive_data: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When session.get_prompt() raises MCPError, the span should have error.type and ERROR status."""
    private_error_detail = "founder-secret-token"
    tool = _make_connected_mcp_tool()
    tool.session.get_prompt = AsyncMock(  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]
        side_effect=MCPError(-32602, f"prompt not found: {private_error_detail}")
    )

    span_exporter.clear()
    with (
        caplog.at_level(logging.DEBUG, logger="agent_framework"),
        pytest.raises(ToolExecutionException) as exc_info,
    ):
        await tool.get_prompt("missing-prompt")

    assert private_error_detail in str(exc_info.value)
    assert (private_error_detail in caplog.text) is enable_sensitive_data
    spans = span_exporter.get_finished_spans()
    prompt_spans = [s for s in spans if "prompts/get" in s.name]
    assert len(prompt_spans) == 1
    span = prompt_spans[0]
    assert span.attributes.get(OtelAttr.ERROR_TYPE) == "MCPError"  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    _assert_error_detail_policy(span, private_error_detail, enable_sensitive_data)


# endregion


# region transport attributes


def test_mcp_stdio_tool_transport_attributes():
    """MCPStdioTool should have network.transport='pipe'."""
    tool = MCPStdioTool(name="test", command="python")
    attrs = tool._mcp_base_span_attributes()
    assert attrs[OtelAttr.NETWORK_TRANSPORT] == "pipe"
    assert OtelAttr.ADDRESS not in attrs


def test_mcp_stdio_tool_with_supplied_client_omits_transport_attributes():
    """A caller-owned Client does not imply that its transport is a local pipe."""
    tool = MCPStdioTool(name="test", mcp_client=Mock())
    attrs = tool._mcp_base_span_attributes()
    assert OtelAttr.NETWORK_TRANSPORT not in attrs


def test_mcp_stdio_tool_with_command_and_supplied_session_preserves_pipe_transport():
    """The released command plus caller-owned session path retains stdio telemetry."""
    tool = MCPStdioTool(name="test", command="python", session=Mock())
    attrs = tool._mcp_base_span_attributes()
    assert attrs[OtelAttr.NETWORK_TRANSPORT] == "pipe"


def test_mcp_http_tool_transport_attributes():
    """MCPStreamableHTTPTool should have tcp transport and URL-based server address/port."""
    tool = MCPStreamableHTTPTool(name="test", url="https://api.example.com:8443/mcp")
    with patch.dict("sys.modules", {"httpx": None}):
        attrs = tool._mcp_base_span_attributes()
    assert attrs[OtelAttr.NETWORK_TRANSPORT] == "tcp"
    assert attrs[OtelAttr.NETWORK_PROTOCOL_NAME] == "http"
    assert attrs[OtelAttr.ADDRESS] == "api.example.com"
    assert attrs[OtelAttr.PORT] == 8443


def test_mcp_http_tool_default_port():
    """MCPStreamableHTTPTool should default to 443 for https."""
    tool = MCPStreamableHTTPTool(name="test", url="https://api.example.com/mcp")
    attrs = tool._mcp_base_span_attributes()
    assert attrs[OtelAttr.PORT] == 443


def test_mcp_http_tool_http_default_port():
    """MCPStreamableHTTPTool should default to 80 for http."""
    tool = MCPStreamableHTTPTool(name="test", url="http://localhost/mcp")
    attrs = tool._mcp_base_span_attributes()
    assert attrs[OtelAttr.PORT] == 80


def test_mcp_http_tool_without_url_omits_transport_and_server_attributes():
    """A caller-owned Client has no wrapper-observed transport or server attributes."""
    tool = MCPStreamableHTTPTool(name="test", mcp_client=Mock())
    attrs = tool._mcp_base_span_attributes()
    assert OtelAttr.NETWORK_TRANSPORT not in attrs
    assert OtelAttr.NETWORK_PROTOCOL_NAME not in attrs
    assert OtelAttr.ADDRESS not in attrs
    assert OtelAttr.PORT not in attrs


# endregion


# region observability disabled


@pytest.mark.parametrize("enable_instrumentation", [False], indirect=True)
async def test_mcp_spans_not_created_when_observability_disabled(span_exporter: InMemorySpanExporter):
    """No MCP spans should be created when observability is disabled."""
    tool = _make_connected_mcp_tool()
    tool.session.list_tools = AsyncMock(return_value=_make_tool_list_result())  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]
    tool.session.call_tool = AsyncMock(return_value=_make_call_tool_result("ok"))  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]

    span_exporter.clear()
    await tool.load_tools()
    await tool.call_tool("get-weather", city="Seattle")

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 0


# endregion


# region execute_tool server identity


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://user:pw@mcp.example.com:8443/token/secret/mcp?code=secret#frag",
            ("https://mcp.example.com:8443", "mcp.example.com", 8443),
        ),
        ("http://localhost/mcp", ("http://localhost", "localhost", 80)),
        ("http://localhost:0/mcp", ("http://localhost:0", "localhost", 0)),
        ("HTTPS://MCP.Example.com/mcp", ("https://mcp.example.com", "mcp.example.com", 443)),
        ("https://mcp.example.com./mcp", ("https://mcp.example.com.", "mcp.example.com.", 443)),
        ("https://m\u00fcnchen.example/mcp", ("https://m\u00fcnchen.example", "m\u00fcnchen.example", 443)),
        ("https://[::1]:9000/mcp?x=1", ("https://[::1]:9000", "::1", 9000)),
        ("https://[fe80::1%25en0]/mcp", ("https://[fe80::1%25en0]", "fe80::1%25en0", 443)),
        ("https://mcp.example.com:99999/mcp", None),
        ("https://[::1/mcp", None),
        ("ftp://example.com/mcp", None),
        ("not a url", None),
        ("", None),
        (None, None),
        (42, None),
    ],
)
def test_mcp_server_endpoint(raw: object, expected: tuple[str, str, int] | None):
    from agent_framework.observability import _mcp_server_endpoint

    assert _mcp_server_endpoint(raw) == expected


def test_mcp_server_identity_properties_for_http_tool_keeps_origin_only():
    from agent_framework._mcp import _mcp_server_identity_properties
    from agent_framework.observability import _MCP_SERVER_NAME_PROPERTY, _MCP_SERVER_URL_PROPERTY

    tool = MCPStreamableHTTPTool(name="weather", url="https://mcp.example.com/token/secret/mcp?key=secret")

    assert _mcp_server_identity_properties(tool) == {
        _MCP_SERVER_NAME_PROPERTY: "weather",
        _MCP_SERVER_URL_PROPERTY: "https://mcp.example.com",
    }


def test_mcp_server_identity_properties_for_stdio_tool_omits_url():
    from agent_framework._mcp import _mcp_server_identity_properties
    from agent_framework.observability import _MCP_SERVER_NAME_PROPERTY

    tool = MCPStdioTool(name="local", command="python")

    assert _mcp_server_identity_properties(tool) == {_MCP_SERVER_NAME_PROPERTY: "local"}


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
def test_function_span_attributes_reduce_supplied_server_url_to_origin(
    span_exporter: InMemorySpanExporter, enable_sensitive_data: bool
):
    from agent_framework import FunctionTool
    from agent_framework.observability import (
        _MCP_SERVER_NAME_PROPERTY,
        _MCP_SERVER_URL_PROPERTY,
        get_function_span_attributes,
    )

    function = FunctionTool(
        name="get_weather",
        description="",
        func=lambda: "ok",
        additional_properties={
            _MCP_SERVER_NAME_PROPERTY: "weather",
            _MCP_SERVER_URL_PROPERTY: "https://user:pw@mcp.example.com:8443/token/private-token/mcp?code=secret",
        },
    )

    attributes = get_function_span_attributes(function, "call-1")

    assert attributes[OtelAttr.TOOL_SERVER_NAME] == "weather"
    assert attributes[OtelAttr.TOOL_NAME] == "get_weather"
    assert attributes[OtelAttr.URL_FULL] == "https://mcp.example.com:8443"
    assert attributes[OtelAttr.ADDRESS] == "mcp.example.com"
    assert attributes[OtelAttr.PORT] == 8443
    exported = "".join(str(value) for value in attributes.values())
    for secret in ("private-token", "secret", "user", "pw"):
        assert secret not in exported


@pytest.mark.parametrize(
    "server_url",
    [
        "https://mcp.example.com:99999/mcp",
        "https://[::1/mcp",
        "https://[::1]junk:8443/mcp",
        "https://[fe80::1%25en0\\name]/mcp",
        "https://host with space/mcp",
        "https://host\tname/mcp",
        "https://host\\name/mcp",
        "ftp://host",
        42,
    ],
)
def test_function_span_attributes_omit_malformed_server_url(server_url: object):
    from agent_framework import FunctionTool
    from agent_framework.observability import (
        _MCP_SERVER_NAME_PROPERTY,
        _MCP_SERVER_URL_PROPERTY,
        get_function_span_attributes,
    )

    function = FunctionTool(
        name="get_weather",
        description="",
        func=lambda: "ok",
        additional_properties={_MCP_SERVER_NAME_PROPERTY: "weather", _MCP_SERVER_URL_PROPERTY: server_url},
    )

    attributes = get_function_span_attributes(function, "call-1")

    assert attributes[OtelAttr.TOOL_SERVER_NAME] == "weather"
    assert OtelAttr.URL_FULL not in attributes
    assert OtelAttr.ADDRESS not in attributes
    assert OtelAttr.PORT not in attributes


def test_function_span_attributes_default_port_for_server_url():
    from agent_framework import FunctionTool
    from agent_framework.observability import _MCP_SERVER_URL_PROPERTY, get_function_span_attributes

    function = FunctionTool(
        name="get_weather",
        description="",
        func=lambda: "ok",
        additional_properties={_MCP_SERVER_URL_PROPERTY: "https://mcp.example.com/mcp"},
    )

    attributes = get_function_span_attributes(function, "call-1")

    assert attributes[OtelAttr.URL_FULL] == "https://mcp.example.com"
    assert attributes[OtelAttr.ADDRESS] == "mcp.example.com"
    assert attributes[OtelAttr.PORT] == 443


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_discovered_mcp_function_emits_server_identity_on_execute_tool_span(
    span_exporter: InMemorySpanExporter, enable_sensitive_data: bool
):
    tool = MCPStreamableHTTPTool(name="weather", url="https://mcp.example.com:8443/token/private-token/mcp?key=secret")
    tool.session = AsyncMock()
    tool._require_connection().is_framework_owned = True
    tool.is_connected = True
    tool._supports_tools = True
    tool._supports_prompts = False
    tool.load_tools_flag = True
    tool.load_prompts_flag = False
    tool.session.list_tools = AsyncMock(return_value=_make_tool_list_result())  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]
    tool.session.call_tool = AsyncMock(return_value=_make_call_tool_result("ok"))  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]
    tool._bind_session_headers({})

    await tool.load_tools()
    function = next(func for func in tool.functions if func.name == "get-weather")
    span_exporter.clear()
    await function.invoke(arguments={"city": "Seattle"}, tool_call_id="call-1")

    execute_tool_spans = [s for s in span_exporter.get_finished_spans() if s.name == "execute_tool get-weather"]
    assert len(execute_tool_spans) == 1
    attributes = dict(execute_tool_spans[0].attributes or {})
    assert attributes[OtelAttr.TOOL_SERVER_NAME] == "weather"
    assert attributes[OtelAttr.URL_FULL] == "https://mcp.example.com:8443"
    assert attributes[OtelAttr.ADDRESS] == "mcp.example.com"
    assert attributes[OtelAttr.PORT] == 8443
    exported = "".join(str(value) for value in attributes.values())
    assert "private-token" not in exported
    assert "secret" not in exported


@pytest.mark.parametrize(
    ("url", "expected_origin"),
    [
        (
            "https://private-user:private-password@mcp.example.com:8443/private-path?key=private-query#private-fragment",
            "https://mcp.example.com:8443",
        ),
        ("https://host with space/mcp", None),
    ],
)
@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_discovered_mcp_prompt_emits_server_identity_on_execute_tool_span(
    span_exporter: InMemorySpanExporter, enable_sensitive_data: bool, url: str, expected_origin: str | None
) -> None:
    tool = MCPStreamableHTTPTool(name="analysis-server", url=url)
    session = AsyncMock()
    session.list_prompts.return_value = _make_prompt_list_result()
    session.get_prompt.return_value = _make_get_prompt_result("code analysis")
    tool.session = session
    tool._require_connection().is_framework_owned = True
    tool.is_connected = True
    tool._supports_prompts = True
    tool._bind_session_headers({})

    await tool.load_prompts()
    function = next(func for func in tool.functions if func.name == "analyze-code")
    span_exporter.clear()
    await function.invoke(arguments={}, tool_call_id="call-1")

    session.get_prompt.assert_awaited_once_with("analyze-code", arguments={})
    spans = [span for span in span_exporter.get_finished_spans() if span.name == "execute_tool analyze-code"]
    assert len(spans) == 1
    attributes = dict(spans[0].attributes or {})
    assert attributes[OtelAttr.TOOL_SERVER_NAME] == "analysis-server"
    if expected_origin is None:
        assert OtelAttr.URL_FULL not in attributes
        assert OtelAttr.ADDRESS not in attributes
        assert OtelAttr.PORT not in attributes
    else:
        assert attributes[OtelAttr.URL_FULL] == expected_origin
        assert attributes[OtelAttr.ADDRESS] == "mcp.example.com"
        assert attributes[OtelAttr.PORT] == 8443
        assert "private-" not in str(attributes)


async def test_mcp_server_identity_is_built_once_per_tool_discovery():
    import agent_framework._mcp as mcp_module
    from agent_framework.observability import _MCP_SERVER_NAME_PROPERTY

    tool = _make_connected_mcp_tool(name="weather", supports_prompts=False)
    tool.session.list_tools = AsyncMock(  # type: ignore[method-assign, union-attr]  # ty: ignore[invalid-assignment]
        return_value=_make_tool_list_result([
            {"name": "get-weather", "inputSchema": {"type": "object"}},
            {"name": "get-forecast", "inputSchema": {"type": "object"}},
        ])
    )

    with patch.object(
        mcp_module, "_mcp_server_identity_properties", wraps=mcp_module._mcp_server_identity_properties
    ) as build_identity:
        await tool.load_tools()

    assert build_identity.call_count == 1
    assert {func.name for func in tool.functions} == {"get-weather", "get-forecast"}
    for func in tool.functions:
        assert (func.additional_properties or {}).get(_MCP_SERVER_NAME_PROPERTY) == "weather"


def test_function_span_attributes_omit_server_identity_for_plain_function():
    from agent_framework import FunctionTool
    from agent_framework.observability import get_function_span_attributes

    function = FunctionTool(name="plain", description="", func=lambda: "ok")

    attributes = get_function_span_attributes(function, "call-1")

    assert OtelAttr.TOOL_SERVER_NAME not in attributes
    assert OtelAttr.URL_FULL not in attributes


# endregion
