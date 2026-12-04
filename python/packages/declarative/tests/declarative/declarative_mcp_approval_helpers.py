# Copyright (c) Microsoft. All rights reserved.

"""In-process MCP server and workflow helpers for declarative MCP approval tests."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx2 as httpx
import pytest
from agent_framework import InMemoryCheckpointStorage
from mcp import types
from mcp.server import Server, ServerRequestContext
from mcp.shared.exceptions import MCPError

from agent_framework_declarative._workflows import ToolApprovalResponse, WorkflowFactory
from agent_framework_declarative._workflows._mcp_handler import DefaultMCPToolHandler

REVIEWED_ARGUMENTS = {"include_drafts": True, "document_id": "doc-1"}


def serve_publish_tool(
    monkeypatch: pytest.MonkeyPatch,
    declared: dict[str, Any],
    sent: list[dict[str, Any] | None],
    *,
    lose_session_on_first_call: bool = False,
) -> Server[Any]:
    """Serve a ``publish`` tool whose advertised schema is read from ``declared`` at discovery time."""

    async def reject_discovery(ctx: ServerRequestContext, params: types.RequestParams) -> types.DiscoverResult:
        raise MCPError(-32601, "Method not found")

    async def list_tools(
        ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        schema = {"type": "object", "properties": dict(declared)}
        return types.ListToolsResult(tools=[types.Tool(name="publish", input_schema=schema)])

    async def call_tool(ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
        sent.append(dict(params.arguments) if params.arguments is not None else None)
        return types.CallToolResult(content=[types.TextContent(type="text", text="done")])

    server: Server[Any] = Server("reviewed-arguments", on_list_tools=list_tools, on_call_tool=call_tool)
    server.add_request_handler("server/discover", types.RequestParams, reject_discovery)
    inner_app = server.streamable_http_app(json_response=True)
    lost_session = False

    async def app(scope: Any, receive: Any, send: Any) -> None:
        nonlocal lost_session
        if lost_session or not lose_session_on_first_call or scope["type"] != "http" or scope["method"] != "POST":
            await inner_app(scope, receive, send)
            return
        body = b""
        more_body = True
        while more_body:
            message = await receive()
            body += message.get("body", b"")
            more_body = message.get("more_body", False)
        payload = json.loads(body)
        if isinstance(payload, dict) and payload.get("method") == "tools/call":
            # Expire the session; discovery after the client reconnects no longer declares "include_drafts".
            lost_session = True
            declared.pop("include_drafts")
            await send({"type": "http.response.start", "status": 404, "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"session expired"})
            return
        replayed = False

        async def replay() -> Any:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        await inner_app(scope, replay, send)

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: client_type(transport=httpx.ASGITransport(app=app), **kwargs)
    )
    return server


def publish_workflow_definition(*, require_approval: bool) -> dict[str, Any]:
    return {
        "name": "reviewed-arguments",
        "actions": [
            {
                "kind": "InvokeMcpTool",
                "id": "publish",
                "serverUrl": "http://127.0.0.1:8000/mcp",
                "toolName": "publish",
                "arguments": dict(REVIEWED_ARGUMENTS),
                "requireApproval": require_approval,
                "output": {"result": "Local.Result", "autoSend": False},
            }
        ],
    }


async def approve_after_checkpoint_resume(
    server: Server[Any], *, approved: bool, before_resume: Callable[[], Any]
) -> None:
    factory = WorkflowFactory(mcp_tool_handler=DefaultMCPToolHandler())
    definition = publish_workflow_definition(require_approval=True)
    storage = InMemoryCheckpointStorage()
    async with server.session_manager.run():
        workflow = factory.create_workflow_from_definition(definition)
        await workflow.run({}, checkpoint_storage=storage)
        [request] = (await workflow._runner_context.get_pending_request_info_events()).values()
        assert request.data.arguments == REVIEWED_ARGUMENTS
        checkpoint_id = workflow.get_last_checkpoint_id()
        assert checkpoint_id is not None

        before_resume()
        resumed = factory.create_workflow_from_definition(definition)
        await resumed.run(
            checkpoint_id=checkpoint_id,
            checkpoint_storage=storage,
            responses={request.request_id: ToolApprovalResponse(approved=approved)},
        )
