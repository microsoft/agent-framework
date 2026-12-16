# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, patch

import jsonschema
import pytest
from agent_framework import (
    Executor,
    WorkflowBuilder,
    WorkflowContext,
    WorkflowEvent,
    WorkflowRunResult,
    executor,
    handler,
)
from agent_framework_hosting import WorkflowState
from mcp import Client, MCPError, types
from mcp.server import Server, ServerRequestContext
from pydantic import ConfigDict, RootModel
from pytest import raises

from agent_framework_hosting_mcp import WorkflowMCPTool


@dataclass
class WorkflowInput:
    """Input exposed as MCP tool arguments."""

    text: str
    repeat: int


class WorkflowInputBatch(RootModel[list[WorkflowInput]]):
    """List input that is its own schema resource, with an $id."""

    model_config = ConfigDict(json_schema_extra={"$id": "https://example.invalid/batch"})


def create_workflow():
    """Create a workflow with an object-shaped input."""

    @executor(id="repeat")
    async def repeat_text(value: WorkflowInput, ctx: WorkflowContext[object, str]) -> None:
        await ctx.yield_output(value.text * value.repeat)

    return WorkflowBuilder(
        start_executor=repeat_text,
        name="Repeat Workflow",
        description="Repeat text a requested number of times.",
        output_from=[repeat_text],
    ).build()


async def test_workflow_tool_derives_object_schema_and_runs_workflow() -> None:
    tool: WorkflowMCPTool[Any] = WorkflowMCPTool(
        WorkflowState(create_workflow, cache_target=False),
        name="repeat_text",
    )

    definition = (await tool.list_tools()).tools[0]
    result = await tool.call_tool("repeat_text", {"text": "go", "repeat": 2})

    assert definition.description == "Repeat text a requested number of times."
    assert definition.input_schema["type"] == "object"
    assert definition.input_schema["properties"]["text"]["type"] == "string"
    assert definition.input_schema["properties"]["repeat"]["type"] == "integer"
    assert set(definition.input_schema["required"]) == {"text", "repeat"}
    assert result.content == [types.TextContent(type="text", text="gogo")]


async def test_workflow_tool_wraps_primitive_input() -> None:
    @executor(id="uppercase")
    async def uppercase(value: str, ctx: WorkflowContext[object, str]) -> None:
        await ctx.yield_output(value.upper())

    workflow = WorkflowBuilder(start_executor=uppercase, name="uppercase", output_from=[uppercase]).build()
    tool: WorkflowMCPTool[Any] = WorkflowMCPTool(workflow, argument_name="text")

    definition = (await tool.list_tools()).tools[0]
    result = await tool.call_tool("uppercase", {"text": "hello"})

    assert definition.input_schema == {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": False,
    }
    assert result.content == [types.TextContent(type="text", text="HELLO")]


async def test_workflow_tool_wrapped_input_keeps_defs_resolvable() -> None:
    """A wrapped non-object input keeps its $defs at the root, so "#/$defs/..." references still resolve."""

    @executor(id="total")
    async def total(values: list[WorkflowInput], ctx: WorkflowContext[object, str]) -> None:
        await ctx.yield_output(str(sum(value.repeat for value in values)))

    workflow = WorkflowBuilder(start_executor=total, name="total", output_from=[total]).build()
    tool: WorkflowMCPTool[Any] = WorkflowMCPTool(workflow, argument_name="values")

    schema = (await tool.list_tools()).tools[0].input_schema
    arguments = {"values": [{"text": "a", "repeat": 2}]}

    assert "WorkflowInput" in schema["$defs"]
    assert "$defs" not in schema["properties"]["values"]
    jsonschema.validate(arguments, schema)
    with raises(jsonschema.ValidationError):
        jsonschema.validate({"values": [{"text": "a"}]}, schema)
    result = await tool.call_tool("total", arguments)
    assert result.content == [types.TextContent(type="text", text="2")]


async def test_workflow_tool_wrapped_input_with_own_id_keeps_its_defs() -> None:
    """A wrapped input schema with its own $id resolves its references itself, so its $defs stay with it."""

    @executor(id="batch")
    async def batch(values: WorkflowInputBatch, ctx: WorkflowContext[object, str]) -> None:
        await ctx.yield_output(str(len(values.root)))

    workflow = WorkflowBuilder(start_executor=batch, name="batch", output_from=[batch]).build()
    tool: WorkflowMCPTool[Any] = WorkflowMCPTool(workflow, argument_name="values")

    schema = (await tool.list_tools()).tools[0].input_schema

    assert "$defs" not in schema
    assert "WorkflowInput" in schema["properties"]["values"]["$defs"]
    jsonschema.validate({"values": [{"text": "a", "repeat": 2}]}, schema)


async def test_workflow_tool_serializes_structured_output_as_json_text() -> None:
    @executor(id="structured")
    async def structured(value: str, ctx: WorkflowContext[object, dict[str, str]]) -> None:
        await ctx.yield_output({"value": value})

    workflow = WorkflowBuilder(start_executor=structured, name="structured", output_from=[structured]).build()
    tool: WorkflowMCPTool[Any] = WorkflowMCPTool(workflow)

    result = await tool.call_tool("structured", {"input": "hello"})

    assert result.content == [types.TextContent(type="text", text='{"value":"hello"}')]


def test_workflow_tool_rejects_unhandled_external_input_requests() -> None:
    workflow = create_workflow()
    tool: WorkflowMCPTool[Any] = WorkflowMCPTool(workflow)
    result = WorkflowRunResult([
        WorkflowEvent.request_info(
            request_id="approval",
            source_executor_id="review",
            request_data={"question": "Approve?"},
            response_type=bool,
        )
    ])

    with raises(ValueError, match="requires external input"):
        tool.mcp_from_run(result)


def test_workflow_tool_rejects_multiple_start_input_types() -> None:
    class MultipleInputs(Executor):
        @handler
        async def handle_text(self, value: str, ctx: WorkflowContext[object, str]) -> None:
            await ctx.yield_output(value)

        @handler
        async def handle_number(self, value: int, ctx: WorkflowContext[object, str]) -> None:
            await ctx.yield_output(str(value))

    workflow = WorkflowBuilder(
        start_executor=MultipleInputs(id="multiple"),
        name="multiple",
        output_from="all",
    ).build()
    tool: WorkflowMCPTool[Any] = WorkflowMCPTool(workflow)

    with raises(ValueError, match="exactly one"):
        tool._tool_for_workflow(workflow)  # pyright: ignore[reportPrivateUsage]


async def test_workflow_tool_rejects_unknown_tool_name() -> None:
    tool: WorkflowMCPTool[Any] = WorkflowMCPTool(create_workflow(), name="repeat_text")

    with raises(MCPError, match="Unknown MCP tool") as exc_info:
        await tool.call_tool("unknown", {"text": "go", "repeat": 2})

    assert exc_info.value.code == types.INVALID_PARAMS


async def test_workflow_tool_rejects_invalid_input() -> None:
    tool: WorkflowMCPTool[Any] = WorkflowMCPTool(create_workflow(), name="repeat_text")

    with raises(MCPError) as exc_info:
        await tool.call_tool("repeat_text", {"text": "go", "repeat": "not-a-number"})

    assert exc_info.value.code == types.INVALID_PARAMS
    assert "$.repeat (failed 'int_parsing')" in str(exc_info.value)
    assert "not-a-number" not in str(exc_info.value)


async def test_workflow_tool_returns_generic_error_result_on_execution_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    workflow = create_workflow()
    tool: WorkflowMCPTool[Any] = WorkflowMCPTool(workflow, name="repeat_text")

    with patch.object(workflow, "run", AsyncMock(side_effect=RuntimeError("secret endpoint https://internal"))):
        result = await tool.call_tool("repeat_text", {"text": "go", "repeat": 2})

    assert result.is_error
    assert result.content == [types.TextContent(type="text", text="Error executing tool repeat_text")]
    assert "error_type=RuntimeError" in caplog.text
    assert "secret endpoint" not in caplog.text


async def test_workflow_tool_returns_generic_error_result_when_factory_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def failing_factory() -> Any:
        raise RuntimeError("secret endpoint https://internal")

    tool: WorkflowMCPTool[Any] = WorkflowMCPTool(WorkflowState(failing_factory, cache_target=False), name="repeat_text")

    result = await tool.call_tool("repeat_text", {"text": "go", "repeat": 2})

    assert result.is_error
    assert result.content == [types.TextContent(type="text", text="Error executing tool repeat_text")]
    assert "secret endpoint" not in caplog.text


async def test_workflow_tool_returns_error_result_when_workflow_requests_external_input() -> None:
    workflow = create_workflow()
    tool: WorkflowMCPTool[Any] = WorkflowMCPTool(workflow, name="repeat_text")
    pending = WorkflowRunResult([
        WorkflowEvent.request_info(
            request_id="approval",
            source_executor_id="review",
            request_data={"question": "Approve?"},
            response_type=bool,
        )
    ])

    with patch.object(workflow, "run", AsyncMock(return_value=pending)):
        result = await tool.call_tool("repeat_text", {"text": "go", "repeat": 2})

    assert result.is_error
    assert isinstance(result.content[0], types.TextContent)
    assert "requires external input" in result.content[0].text


@pytest.mark.parametrize(
    ("mode", "expected_version"),
    [
        ("auto", "2026-07-28"),
        ("legacy", "2025-11-25"),
    ],
)
async def test_workflow_tool_serves_both_protocol_eras(mode: str, expected_version: str) -> None:
    workflow_tool: WorkflowMCPTool[Any] = WorkflowMCPTool(create_workflow(), name="repeat_text")

    async def list_tools(
        _ctx: ServerRequestContext[dict[str, Any]], _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return await workflow_tool.list_tools()

    async def call_tool(
        _ctx: ServerRequestContext[dict[str, Any]], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        return await workflow_tool.call_tool(params.name, params.arguments or {})

    server = Server("test-server", on_list_tools=list_tools, on_call_tool=call_tool)

    async with Client(server, mode=mode) as mcp_client:
        tools = await mcp_client.list_tools()
        result = await mcp_client.call_tool("repeat_text", {"text": "go", "repeat": 2})

        assert mcp_client.protocol_version == expected_version
        assert [tool.name for tool in tools.tools] == ["repeat_text"]
        assert result.result_type == "complete"
        assert not result.is_error
        assert result.content == [types.TextContent(type="text", text="gogo")]
