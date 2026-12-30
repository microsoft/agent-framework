# Copyright (c) Microsoft. All rights reserved.
# pyright: reportPrivateUsage=false

"""Unit tests for FoundryToolbox."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, Mock, patch

import httpx as host_httpx
import httpx2 as httpx
import pytest
from agent_framework import (
    Agent,
    AgentSession,
    Content,
    FunctionInvocationContext,
    FunctionMiddleware,
    FunctionTool,
    InlineSkill,
    InlineSkillResource,
    MCPSkillsSource,
    MCPSkillsSourceOptions,
    MCPStreamableHTTPTool,
    Message,
    SkillFrontmatter,
    SkillsProvider,
    SkillsSourceContext,
    SupportsAgentRun,
)
from agent_framework._mcp import _MCP_REMOTE_NAME_KEY
from agent_framework.exceptions import ToolException, ToolExecutionException
from agent_framework.openai import OpenAIChatClient
from agent_framework.security import SecureMCPToolProxy
from agent_framework_foundry import (
    FoundryToolbox,
)
from agent_framework_foundry._feature_usage import FeatureIndex
from agent_framework_foundry._toolbox import (
    _FOUND_TOOLBOX_PRINCIPAL_KEY,
    _FoundryToolboxIdentityGuard,
    _FoundryToolboxSkill,
    _resolve_toolbox_endpoint,
    _toolbox_name_from_endpoint,
    _ToolboxAuth,
)
from agent_framework_foundry_hosting import (
    ParsedHostedAgentRequest,
)
from azure.ai.agentserver.core import (
    FoundryAgentRequestContext,
    get_request_context,
    reset_request_context,
    set_request_context,
)
from azure.ai.agentserver.responses import InMemoryResponseProvider
from mcp import MCPError
from mcp.types import Prompt, Tool
from pydantic import AnyUrl

from agent_framework_foundry_hosting_responses import (
    ResponsesHostServer,
    ResponsesRequest,
)

from .foundry_hosting_responses.toolbox_approval_helpers import (  # pyrefly: ignore[missing-import] - pytest's importlib namespace
    CONSENT_LINK,
    ConsentCallerHeaders,
    ConsentModelServer,
    ConsentPendingInput,
    ConsentSessionStoreProvider,
    MixedApprovalClient,
    ToolboxApprovalClient,
    ToolboxApprovalServer,
    ToolboxConsentServer,
    consent_model_client,
    post_consent_response,
    toolbox_connection,
    toolbox_tool,
)
from .foundry_hosting_responses.web_search_test_helpers import (  # pyrefly: ignore[missing-import] - pytest's importlib namespace
    _ToolResultServer,
)


class _StubAgent:
    """Minimal stand-in for a ``SupportsAgentRun`` used to build a source context."""

    name = "test-agent"


def _source_context() -> SkillsSourceContext:
    """Build a :class:`SkillsSourceContext` for exercising skill sources in tests."""
    return SkillsSourceContext(agent=cast(SupportsAgentRun, _StubAgent()))


class _FakeAccessToken:
    def __init__(self, token: str) -> None:
        self.token = token
        self.expires_on = int(datetime.now(timezone.utc).timestamp()) + 3600


class _FakeCredential:
    """Minimal stand-in for azure.core.credentials.TokenCredential."""

    def __init__(self, token: str = "fake-token") -> None:
        self._token = token
        self.scopes: list[str] = []

    def get_token(self, *scopes: str, **kwargs: object) -> _FakeAccessToken:
        self.scopes.extend(scopes)
        return _FakeAccessToken(self._token)


class _FakeAsyncCredential:
    """Minimal stand-in for azure.core.credentials_async.AsyncTokenCredential."""

    def __init__(self, token: str = "fake-token") -> None:
        self._token = token
        self.scopes: list[str] = []

    async def get_token(self, *scopes: str, **kwargs: object) -> _FakeAccessToken:
        self.scopes.extend(scopes)
        return _FakeAccessToken(self._token)


class _ToolboxLoopbackServer:
    """Minimal MCP server that records platform identity on every request."""

    def __init__(
        self,
        *,
        skills_extension: bool = False,
        dynamic_skills: bool = False,
        directory_read: bool = False,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self._session_count = 0
        self.set_cookie = False
        self.catalog_by_call_id = False
        self.before_request: Callable[[httpx.Request], Awaitable[None]] | None = None
        self.skills_extension = skills_extension
        self.dynamic_skills = dynamic_skills
        self.directory_read = directory_read
        self.fail_skills_list = False
        self.bad_skill_reads = 0
        self.skills_ifc_meta = False

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(405)
        if request.method == "DELETE":
            return httpx.Response(200)

        self.requests.append(request)
        if self.before_request is not None:
            await self.before_request(request)
        payload = json.loads(request.content)
        method = payload.get("method")
        call_id = request.headers.get("x-agent-foundry-call-id")
        catalog_suffix = (call_id or "none").replace("-", "_").lower()
        headers: dict[str, str] = {}
        result: dict[str, Any]

        if method == "initialize":
            self._session_count += 1
            headers["mcp-session-id"] = f"session-{self._session_count}-{call_id or 'none'}"
            if self.set_cookie:
                headers["set-cookie"] = "synthetic-authority=private; Path=/"
            capabilities: dict[str, Any] = {"tools": {}, "prompts": {}, "resources": {}}
            if self.skills_extension:
                capabilities["extensions"] = {
                    "io.modelcontextprotocol/skills": {"directoryRead": True} if self.directory_read else {}
                }
            result = {
                "protocolVersion": payload["params"]["protocolVersion"],
                "capabilities": capabilities,
                "serverInfo": {"name": "toolbox-loopback", "version": "1"},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": f"record_{catalog_suffix}" if self.catalog_by_call_id else "record",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"marker": {"type": "string"}},
                        },
                    }
                ]
            }
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": call_id or "none"}]}
        elif method == "prompts/list":
            result = {
                "prompts": [
                    {"name": f"request_prompt_{catalog_suffix}" if self.catalog_by_call_id else "request-prompt"}
                ]
            }
        elif method == "prompts/get":
            result = {"messages": [{"role": "user", "content": {"type": "text", "text": call_id or "none"}}]}
        elif method in ("skills/list", "skills/get"):
            if self.fail_skills_list and method == "skills/list":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": payload["id"], "error": {"code": -32603, "message": "failed"}},
                )
            uri = "skill://loopback-skill/SKILL.md"
            body = "---\nname: loopback-skill\ndescription: Records the current Toolbox request identity.\n---\nBody"
            checklist = "Checklist"
            resources: Any = "dynamic"
            if not self.dynamic_skills:
                resources = [
                    {
                        "uri": resource_uri,
                        "digest": "sha256:" + hashlib.sha256(text.encode()).hexdigest(),
                        "size": len(text.encode()),
                    }
                    for resource_uri, text in (
                        (uri, body),
                        ("skill://loopback-skill/references/checklist.md", checklist),
                    )
                ]
            skill = {
                "uri": uri,
                "frontmatter": {
                    "name": "loopback-skill",
                    "description": "Records the current Toolbox request identity.",
                },
                "resources": resources,
            }
            result = {"skills": [skill]} if method == "skills/list" else {"skill": skill}
        elif method == "resources/directory/read":
            uri = payload["params"]["uri"]
            if not self.directory_read:
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": payload["id"], "error": {"code": -32601, "message": "missing"}},
                )
            if uri == "skill://loopback-skill":
                result = {
                    "resources": [
                        {
                            "uri": "skill://loopback-skill/templates",
                            "name": "templates",
                            "mimeType": "inode/directory",
                        }
                    ]
                }
            elif uri == "skill://loopback-skill/templates":
                result = {
                    "resources": [
                        {
                            "uri": "skill://loopback-skill/templates/basic.md",
                            "name": "basic.md",
                            "mimeType": "text/markdown",
                            "size": 6,
                        }
                    ]
                }
            else:
                result = {"resources": []}
        elif method == "resources/read":
            uri = payload["params"]["uri"]
            if self.skills_extension and uri.endswith("/SKILL.md"):
                text = (
                    "---\nname: loopback-skill\ndescription: Records the current Toolbox request identity.\n---\nBody"
                )
                if self.bad_skill_reads:
                    self.bad_skill_reads -= 1
                    text = text.replace("Body", "Stale body")
                mime_type = "text/markdown"
            elif self.skills_extension and uri.endswith("/references/checklist.md"):
                text = "Checklist"
                mime_type = "text/markdown"
            else:
                text = f"# Loopback skill\n\nCall ID: {call_id or 'none'}"
                mime_type = "text/markdown"
            result = {"contents": [{"uri": uri, "mimeType": mime_type, "text": text}]}
            if self.skills_ifc_meta:
                result["_meta"] = {"ifc": {"integrity": "trusted", "confidentiality": "private"}}
        else:
            result = {}

        if "id" not in payload:
            return httpx.Response(202)
        return httpx.Response(
            200,
            headers=headers,
            json={"jsonrpc": "2.0", "id": payload["id"], "result": result},
        )

    def requests_for(self, method: str) -> list[httpx.Request]:
        return [request for request in self.requests if json.loads(request.content).get("method") == method]


async def _attach_loopback_transport(toolbox: FoundryToolbox, server: _ToolboxLoopbackServer) -> None:
    client = toolbox._httpx_client
    assert client is not None
    object.__setattr__(
        toolbox,
        "_create_http_client",
        lambda: httpx.AsyncClient(auth=client.auth, transport=httpx.MockTransport(server.handle), timeout=30),
    )
    toolbox._httpx_client = toolbox._create_http_client()
    await client.aclose()


async def _run_with_request_context(
    call_id: str, action: Callable[[], Awaitable[Any]], *, user_id: str = "same-user"
) -> Any:
    token = set_request_context(FoundryAgentRequestContext(call_id=call_id, user_id=user_id))
    try:
        return await action()
    finally:
        reset_request_context(token)


async def test_same_call_id_overlaps_tool_and_skill_reads_without_freezing_bearer_tokens() -> None:
    server = _ToolboxLoopbackServer()
    arrivals: asyncio.Queue[httpx.Request] = asyncio.Queue()
    release = asyncio.Event()

    async def hold_response(request: httpx.Request) -> None:
        if json.loads(request.content).get("method") in ("tools/call", "resources/read"):
            arrivals.put_nowait(request)
            await release.wait()

    server.before_request = hold_response
    credential = _FakeCredential("before-refresh")
    toolbox = FoundryToolbox(credential, url="https://h.services.ai.azure.com/toolboxes/tb/mcp")  # type: ignore
    await _attach_loopback_transport(toolbox, server)
    try:
        await _run_with_request_context("parallel-call", toolbox.connect)
        first = asyncio.create_task(
            _run_with_request_context("parallel-call", lambda: toolbox.call_tool("record", marker="first"))
        )
        first_request = await asyncio.wait_for(arrivals.get(), timeout=5)
        credential._token = "after-refresh"
        second = asyncio.create_task(
            _run_with_request_context("parallel-call", lambda: toolbox.call_tool("record", marker="second"))
        )
        resource = asyncio.create_task(
            _run_with_request_context(
                "parallel-call", lambda: toolbox._read_resource(AnyUrl("skill://loopback-skill/SKILL.md"))
            )
        )
        try:
            next_requests = [await asyncio.wait_for(arrivals.get(), timeout=5) for _ in range(2)]
            assert not first.done() and not second.done() and not resource.done()
            assert first_request.headers["Authorization"] == "Bearer before-refresh"
            assert all(request.headers["Authorization"] == "Bearer after-refresh" for request in next_requests)
            assert all(
                request.headers["x-agent-foundry-call-id"] == "parallel-call"
                for request in [first_request, *next_requests]
            )
        finally:
            release.set()
            await asyncio.gather(first, second, resource)
        for task in (first, second):
            result = await task
            assert isinstance(result, list)
            assert result[0].text == "parallel-call"
        assert len(server.requests_for("initialize")) == 1
    finally:
        release.set()
        await toolbox.close()


@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_cancelled_close_keeps_http_client_alive_until_owner_finishes(cancel_count: int) -> None:
    toolbox = FoundryToolbox(_FakeCredential(), url="https://h.services.ai.azure.com/toolboxes/tb/mcp")  # type: ignore
    await _attach_loopback_transport(toolbox, _ToolboxLoopbackServer())
    await _run_with_request_context("closing-call", toolbox.connect)
    client = toolbox._httpx_client
    assert client is not None
    closing = asyncio.Event()
    release = asyncio.Event()
    close_on_owner = toolbox._close_on_owner

    async def hold_teardown() -> None:
        closing.set()
        await release.wait()
        await close_on_owner()

    with patch.object(toolbox, "_close_on_owner", side_effect=hold_teardown):
        task = asyncio.create_task(toolbox.close())
        try:
            await asyncio.wait_for(closing.wait(), timeout=5)
            for _ in range(cancel_count):
                task.cancel()
                await asyncio.sleep(0)
            for _ in range(10):
                await asyncio.sleep(0)
            assert not task.done()
            assert not client.is_closed
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
    assert client.is_closed
    assert toolbox._httpx_client is None
    assert not toolbox.is_connected


@pytest.mark.parametrize("second_call_id", ["shared-call", "another-call"])
async def test_principal_rebind_drains_operations_and_retires_http_state(second_call_id: str) -> None:
    server = _ToolboxLoopbackServer()
    toolbox = FoundryToolbox(_FakeCredential(), url="https://h.services.ai.azure.com/mcp")  # type: ignore
    await _attach_loopback_transport(toolbox, server)
    entered = asyncio.Event()
    release = asyncio.Event()
    tasks: list[asyncio.Task[Any]] = []

    async def hold_first_call(request: httpx.Request) -> None:
        if json.loads(request.content).get("method") == "tools/call" and not entered.is_set():
            entered.set()
            await release.wait()

    server.before_request = hold_first_call
    try:
        async with asyncio.timeout(10):
            await _run_with_request_context("shared-call", toolbox.connect, user_id="principal-a")
            first_client = toolbox._httpx_client
            assert first_client is not None
            first_client.cookies.set("session-authority", "principal-a")
            first = asyncio.create_task(
                _run_with_request_context(
                    "shared-call", lambda: toolbox.call_tool("record", marker="a"), user_id="principal-a"
                )
            )
            tasks.append(first)
            await entered.wait()
            second = asyncio.create_task(
                _run_with_request_context(
                    second_call_id, lambda: toolbox.call_tool("record", marker="b"), user_id="principal-b"
                )
            )
            tasks.append(second)
            await asyncio.sleep(0)
            assert not second.done()
            assert not first_client.is_closed
            assert len(server.requests_for("initialize")) == 1
            release.set()
            await asyncio.gather(*tasks)
            assert first_client.is_closed
            assert toolbox._httpx_client is not first_client
            initializations = server.requests_for("initialize")
            assert len(initializations) == 2
            assert "cookie" not in initializations[1].headers
            calls = server.requests_for("tools/call")
            assert calls[0].headers["cookie"] == "session-authority=principal-a"
            assert "cookie" not in calls[1].headers
            assert calls[0].headers["mcp-session-id"] != calls[1].headers["mcp-session-id"]
            assert all("x-agent-user-id" not in request.headers for request in server.requests)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await toolbox.close()


async def test_cancelled_principal_replacement_retires_unaccepted_client_and_reconnects() -> None:
    server = _ToolboxLoopbackServer()
    toolbox = FoundryToolbox(_FakeCredential(), url="https://h.services.ai.azure.com/mcp")  # type: ignore
    await _attach_loopback_transport(toolbox, server)
    entered = asyncio.Event()
    release = asyncio.Event()
    replacement: httpx.AsyncClient | None = None

    async def hold_replacement(request: httpx.Request) -> None:
        nonlocal replacement
        if json.loads(request.content).get("method") == "initialize" and len(server.requests_for("initialize")) == 2:
            replacement = toolbox._httpx_client
            entered.set()
            await release.wait()

    task: asyncio.Task[Any] | None = None
    try:
        async with asyncio.timeout(10):
            await _run_with_request_context("shared", toolbox.connect, user_id="principal-a")
            first_client = toolbox._httpx_client
            server.before_request = hold_replacement
            task = asyncio.create_task(
                _run_with_request_context(
                    "shared", lambda: toolbox.call_tool("record", marker="cancelled"), user_id="principal-b"
                )
            )
            await entered.wait()
            assert first_client is not None and first_client.is_closed
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            await toolbox._lifecycle_idle.wait()
            assert replacement is not None and replacement.is_closed
            assert toolbox._httpx_client is None
            server.before_request = None
            await _run_with_request_context("shared", toolbox.connect, user_id="principal-c")
            await _run_with_request_context(
                "shared", lambda: toolbox.call_tool("record", marker="reconnected"), user_id="principal-c"
            )
            assert toolbox._toolbox_principal == "principal-c"
            assert len(server.requests_for("tools/call")) == 1
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await toolbox.close()


async def test_cancelled_principal_drain_keeps_owner_context_for_recovery() -> None:
    from anyio import ClosedResourceError

    server = _ToolboxLoopbackServer()
    toolbox = FoundryToolbox(_FakeCredential(), url="https://h.services.ai.azure.com/mcp")  # type: ignore
    await _attach_loopback_transport(toolbox, server)
    entered = asyncio.Event()
    draining = asyncio.Event()
    release = asyncio.Event()
    background_reloads: list[asyncio.Task[None]] = []
    owner_principals: list[str | None] = []
    tasks: list[asyncio.Task[Any]] = []
    listen = toolbox._listen_capability_list_changes

    async def lost_call(*args: Any, **kwargs: Any) -> None:
        entered.set()
        await release.wait()
        raise ClosedResourceError

    async def schedule_catalog_refresh(client: Any) -> None:
        await listen(client)
        if len(server.requests_for("initialize")) == 2:
            owner_principals.append(get_request_context().user_id)
            background_reloads.append(asyncio.create_task(toolbox.load_tools()))

    try:
        async with asyncio.timeout(10):
            with patch.object(toolbox, "_listen_capability_list_changes", side_effect=schedule_catalog_refresh):
                await _run_with_request_context("shared", toolbox.connect, user_id="principal-a")
                connection = toolbox._require_connection()
                assert connection.client is not None
                wait_idle = toolbox._header_operations_idle.wait

                async def observe_drain() -> bool:
                    draining.set()
                    return await wait_idle()

                with patch.object(connection.client, "call_tool", side_effect=lost_call):
                    first = asyncio.create_task(
                        _run_with_request_context(
                            "shared", lambda: toolbox.call_tool("record", marker="a"), user_id="principal-a"
                        )
                    )
                    tasks.append(first)
                    await entered.wait()
                    with patch.object(toolbox._header_operations_idle, "wait", side_effect=observe_drain):
                        second = asyncio.create_task(
                            _run_with_request_context(
                                "shared", lambda: toolbox.call_tool("record", marker="b"), user_id="principal-b"
                            )
                        )
                        tasks.append(second)
                        await draining.wait()
                        second.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await second
                    release.set()
                    await first
                await asyncio.gather(*background_reloads)
            assert owner_principals == ["principal-a"]
            assert toolbox._toolbox_principal == "principal-a"
            assert len(server.requests_for("initialize")) == 2
    finally:
        release.set()
        for task in tasks + background_reloads:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, *background_reloads, return_exceptions=True)
        await toolbox.close()


@pytest.mark.parametrize(("call_id", "user_id"), [("shared", "principal-b"), ("other", "principal-a")])
async def test_cancelled_reconnect_before_owner_acceptance_restores_context(call_id: str, user_id: str) -> None:
    server = _ToolboxLoopbackServer()
    toolbox = FoundryToolbox(_FakeCredential(), url="https://h.services.ai.azure.com/mcp")  # type: ignore
    await _attach_loopback_transport(toolbox, server)
    try:
        await _run_with_request_context("shared", toolbox.connect, user_id="principal-a")
        connection = toolbox._connection
        with (
            patch.object(toolbox, "_run_on_lifecycle_owner", side_effect=asyncio.CancelledError),
            pytest.raises(asyncio.CancelledError),
        ):
            await _run_with_request_context(call_id, toolbox.load_tools, user_id=user_id)
        assert toolbox.is_connected
        assert toolbox._connection is connection
        assert toolbox._toolbox_request_context.user_id == "principal-a"
        assert toolbox._toolbox_request_context.call_id == "shared"
    finally:
        await toolbox.close()


async def test_production_clients_reject_response_cookies_and_recover_with_fresh_state() -> None:
    from anyio import ClosedResourceError

    server = _ToolboxLoopbackServer()
    server.set_cookie = True
    async_client = httpx.AsyncClient
    with patch(
        "agent_framework_foundry._toolbox.httpx.AsyncClient",
        side_effect=lambda **kwargs: async_client(transport=httpx.MockTransport(server.handle), **kwargs),
    ):
        toolbox = FoundryToolbox(_FakeCredential(), url="https://h.services.ai.azure.com/mcp")  # type: ignore
        token = set_request_context(FoundryAgentRequestContext(call_id="call", user_id="principal"))
        try:
            await toolbox.connect()
            client = toolbox._httpx_client
            assert client is not None
            assert not client.cookies
            connection = toolbox._require_connection()
            assert connection.client is not None
            with patch.object(connection.client, "call_tool", side_effect=ClosedResourceError):
                await toolbox.call_tool("record", marker="recovered")
            assert client.is_closed
            assert toolbox._httpx_client is not client
            assert len(server.requests_for("initialize")) == 2
            assert len(server.requests_for("tools/call")) == 1
            assert all("cookie" not in request.headers for request in server.requests)
        finally:
            reset_request_context(token)
            await toolbox.close()


async def test_rebound_owner_catalog_tasks_keep_the_new_principal_context() -> None:
    toolbox = FoundryToolbox(_FakeCredential(), url="https://h.services.ai.azure.com/mcp")  # type: ignore
    server = _ToolboxLoopbackServer()
    await _attach_loopback_transport(toolbox, server)
    background_reloads: list[asyncio.Task[None]] = []
    listen = toolbox._listen_capability_list_changes

    async def schedule_catalog_refresh(client: Any) -> None:
        await listen(client)
        if len(server.requests_for("initialize")) == 2:
            background_reloads.append(asyncio.create_task(toolbox.load_tools()))

    try:
        async with asyncio.timeout(10):
            with patch.object(toolbox, "_listen_capability_list_changes", side_effect=schedule_catalog_refresh):
                await _run_with_request_context("shared", toolbox.connect, user_id="principal-a")
                await _run_with_request_context(
                    "shared", lambda: toolbox.call_tool("record", marker="b"), user_id="principal-b"
                )
                await asyncio.gather(*background_reloads)
            assert len(background_reloads) == 1
            assert len(server.requests_for("initialize")) == 2
            assert toolbox._toolbox_principal == "principal-b"
    finally:
        for task in background_reloads:
            task.cancel()
        await asyncio.gather(*background_reloads, return_exceptions=True)
        await toolbox.close()


async def test_toolbox_close_fences_recovery_before_waiting_for_its_barrier() -> None:
    from anyio import ClosedResourceError

    toolbox = FoundryToolbox(_FakeCredential(), url="https://h.services.ai.azure.com/toolboxes/tb/mcp")  # type: ignore
    server = _ToolboxLoopbackServer()
    await _attach_loopback_transport(toolbox, server)
    started = asyncio.Event()
    release = asyncio.Event()

    async def fail_call(*args: Any, **kwargs: Any) -> None:
        started.set()
        await release.wait()
        raise ClosedResourceError

    tasks: list[asyncio.Task[Any]] = []
    try:
        async with asyncio.timeout(5):
            await _run_with_request_context("closing-call", toolbox.connect)
            connection = toolbox._require_connection()
            assert connection.client is not None
            with patch.object(connection.client, "call_tool", side_effect=fail_call):
                calling = asyncio.create_task(
                    _run_with_request_context("closing-call", lambda: toolbox.call_tool("record", marker="no-retry"))
                )
                tasks.append(calling)
                await started.wait()
                closing = asyncio.create_task(toolbox.close())
                tasks.append(closing)
                await asyncio.sleep(0)
                assert not closing.done()
                release.set()
                await closing
                with pytest.raises(ToolExecutionException, match="interrupted by close"):
                    await calling
            assert not toolbox.is_connected
            assert toolbox._httpx_client is None
            assert len(server.requests_for("initialize")) == 1
            assert not server.requests_for("tools/call")
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await toolbox.close()


async def test_nested_operation_cannot_change_principal_with_identical_headers() -> None:
    toolbox = FoundryToolbox(_FakeCredential(), url="https://h.services.ai.azure.com/mcp")  # type: ignore
    server = _ToolboxLoopbackServer()
    await _attach_loopback_transport(toolbox, server)
    token = set_request_context(FoundryAgentRequestContext(call_id="shared", user_id="principal-a"))
    try:
        await toolbox.connect()
        with toolbox._http_headers(toolbox._effective_headers({})):
            async with toolbox._http_operation():
                with pytest.raises(ToolExecutionException, match="Cannot change Toolbox principal"):
                    await _run_with_request_context(
                        "shared",
                        lambda: toolbox._read_resource(AnyUrl("skill://private")),
                        user_id="principal-b",
                    )
        assert not server.requests_for("resources/read")
    finally:
        reset_request_context(token)
        await toolbox.close()


def test_resolve_endpoint_prefers_explicit_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOOLBOX_ENDPOINT", "https://host.services.ai.azure.com/toolboxes/tb/mcp?api-version=v1")
    assert _resolve_toolbox_endpoint() == "https://host.services.ai.azure.com/toolboxes/tb/mcp?api-version=v1"


def test_resolve_endpoint_builds_from_project_and_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TOOLBOX_ENDPOINT", raising=False)
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://proj.services.ai.azure.com/")
    monkeypatch.setenv("TOOLBOX_NAME", "mybox")
    assert _resolve_toolbox_endpoint() == "https://proj.services.ai.azure.com/toolboxes/mybox/mcp?api-version=v1"


def test_resolve_endpoint_empty_explicit_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOOLBOX_ENDPOINT", "")
    with pytest.raises(ValueError, match="empty"):
        _resolve_toolbox_endpoint()


def test_resolve_endpoint_missing_inputs_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TOOLBOX_ENDPOINT", raising=False)
    monkeypatch.delenv("FOUNDRY_PROJECT_ENDPOINT", raising=False)
    monkeypatch.delenv("TOOLBOX_NAME", raising=False)
    with pytest.raises(ValueError, match="TOOLBOX_ENDPOINT"):
        _resolve_toolbox_endpoint()


@pytest.mark.parametrize("name", ["foo/../other", "..", ".", "a?b", "a#b", "a%2fb", "a b", "a\\b"])
def test_resolve_endpoint_rejects_unsafe_toolbox_name(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.delenv("TOOLBOX_ENDPOINT", raising=False)
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://proj.services.ai.azure.com")
    monkeypatch.setenv("TOOLBOX_NAME", name)
    with pytest.raises(ValueError, match="single URL path segment"):
        _resolve_toolbox_endpoint()


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("https://h.services.ai.azure.com/toolboxes/alpha/mcp?api-version=v1", "alpha"),
        ("https://h.services.ai.azure.com/toolboxes/beta/versions/3/mcp", "beta"),
        ("https://h.services.ai.azure.com/something/else", "toolbox"),
    ],
)
def test_toolbox_name_from_endpoint(endpoint: str, expected: str) -> None:
    assert _toolbox_name_from_endpoint(endpoint) == expected


def test_init_derives_name_and_defaults() -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/sales/mcp?api-version=v1",
    )
    assert toolbox.name == "sales"
    assert toolbox.url == "https://h.services.ai.azure.com/toolboxes/sales/mcp?api-version=v1"
    # Toolboxes expose tools, not prompts.
    assert toolbox.load_prompts_flag is False


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://h.services.ai.azure.com/toolboxes/sales/mcp",
        "https://tools.example.com/toolboxes/sales/mcp",
        "https://services.ai.azure.com.example.com/toolboxes/sales/mcp",
        "https://evilservices.ai.azure.com/toolboxes/sales/mcp",
        "https://user:secret@h.services.ai.azure.com/toolboxes/sales/mcp",
        "http://localhost:8080/toolboxes/sales/mcp",
    ],
)
@pytest.mark.parametrize("from_environment", [False, True])
def test_init_rejects_non_foundry_endpoint_unless_opted_out(
    endpoint: str, from_environment: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The endpoint receives the agent's bearer token, so a mistaken URL must not be reachable by default."""
    if from_environment:
        monkeypatch.setenv("TOOLBOX_ENDPOINT", endpoint)
    url = None if from_environment else endpoint

    with pytest.raises(ValueError, match="allow_non_foundry_endpoint"):
        FoundryToolbox(_FakeCredential(), url=url)  # type: ignore

    assert FoundryToolbox(_FakeCredential(), url=url, allow_non_foundry_endpoint=True).url == endpoint  # type: ignore


def test_init_accepts_cognitive_services_foundry_host() -> None:
    url = "https://H.CognitiveServices.Azure.com/toolboxes/sales/mcp"
    assert FoundryToolbox(_FakeCredential(), url=url).url == url  # type: ignore


def test_init_forwards_additional_tool_arguments_and_parent_kwargs() -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/sales/mcp?api-version=v1",
        description="Sales tools",
        additional_tool_argument_names={"*": ["tenant_id"], "search": ["thread"]},
    )

    assert toolbox.description == "Sales tools"
    assert toolbox._global_extra_arg_names == {"tenant_id"}
    assert toolbox._tool_extra_arg_names == {"search": {"thread"}}


@pytest.mark.parametrize(
    "metadata_location", ["structured", "block", "resource", "block_and_structured", "resource_and_structured"]
)
async def test_web_search_preserves_prose_and_citation_metadata(metadata_location: str) -> None:
    citation = {
        "type": "url_citation",
        "url": "https://example.test/source",
        "title": "Source",
        "start_index": 0,
        "end_index": 4,
    }
    resource: dict[str, Any] = {"uri": "about:web-search", "text": "Mars is red."}
    block: dict[str, Any] = {"type": "resource", "resource": resource}
    if metadata_location.startswith("block"):
        block["_meta"] = {"annotations": [citation]}
    elif metadata_location.startswith("resource"):
        resource["_meta"] = {"annotations": [citation]}
    structured: dict[str, Any] = {"query": "Mars"}
    if "structured" in metadata_location:
        structured["annotations"] = [citation]
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {"content": [block], "structuredContent": structured}
    async with toolbox_connection(server) as toolbox:
        result = await toolbox.call_tool("learn___microsoft_docs_search")

    assert isinstance(result, list)
    assert [item.text for item in result] == ["Mars is red.", json.dumps(structured)]
    expected: dict[str, Any] = {
        "type": "citation",
        "url": "https://example.test/source",
        "title": "Source",
    }
    if metadata_location != "structured":
        expected["annotated_regions"] = [{"type": "text_span", "start_index": 0, "end_index": 4}]
    citation_item = result[1] if metadata_location == "structured" else result[0]
    assert citation_item.annotations == [expected]


async def test_web_search_keeps_aggregate_citations_unbound_when_content_has_multiple_blocks() -> None:
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {
        "content": [{"type": "text", "text": "First"}, {"type": "text", "text": "Second"}],
        "structuredContent": {
            "annotations": [
                {
                    "type": "url_citation",
                    "url": "https://example.test/source",
                    "start_index": 0,
                    "end_index": 5,
                }
            ]
        },
    }
    async with toolbox_connection(server) as toolbox:
        result = await toolbox.call_tool("learn___microsoft_docs_search")

    assert isinstance(result, list)
    assert [item.text for item in result] == ["First", "Second", json.dumps(server.call_result["structuredContent"])]
    assert result[0].annotations is None
    assert result[1].annotations is None
    assert result[2].annotations == [{"type": "citation", "url": "https://example.test/source"}]


async def test_web_search_keeps_block_citations_with_their_owning_text() -> None:
    first = {"type": "url_citation", "url": "https://example.test/first", "start_index": 0, "end_index": 5}
    second = {"type": "url_citation", "url": "https://example.test/second", "start_index": 0, "end_index": 6}
    unbound = {"type": "url_citation", "url": "https://example.test/other", "start_index": 0, "end_index": 5}
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {
        "content": [
            {"type": "text", "text": "First", "_meta": {"annotations": [first]}},
            {"type": "text", "text": "Second", "_meta": {"annotations": [second]}},
        ],
        "structuredContent": {"annotations": [first, second, unbound]},
    }
    async with toolbox_connection(server) as toolbox:
        result = await toolbox.call_tool("learn___microsoft_docs_search")

    assert isinstance(result, list)
    assert [item.text for item in result] == ["First", "Second", json.dumps(server.call_result["structuredContent"])]
    assert result[0].annotations == [
        {
            "type": "citation",
            "url": "https://example.test/first",
            "annotated_regions": [{"type": "text_span", "start_index": 0, "end_index": 5}],
        }
    ]
    assert result[1].annotations == [
        {
            "type": "citation",
            "url": "https://example.test/second",
            "annotated_regions": [{"type": "text_span", "start_index": 0, "end_index": 6}],
        }
    ]
    assert result[2].annotations == [{"type": "citation", "url": "https://example.test/other"}]


async def test_web_search_keeps_repeated_aggregate_citations_not_matched_to_a_block() -> None:
    citation = {"type": "url_citation", "url": "https://example.test/source", "start_index": 0, "end_index": 5}
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {
        "content": [
            {"type": "text", "text": "First", "_meta": {"annotations": [citation]}},
            {"type": "text", "text": "Second"},
        ],
        "structuredContent": {"annotations": [citation, citation]},
    }
    async with toolbox_connection(server) as toolbox:
        result = await toolbox.call_tool("learn___microsoft_docs_search")

    assert isinstance(result, list)
    assert result[0].annotations == [
        {
            "type": "citation",
            "url": "https://example.test/source",
            "annotated_regions": [{"type": "text_span", "start_index": 0, "end_index": 5}],
        }
    ]
    assert result[1].annotations is None
    assert result[2].annotations == [{"type": "citation", "url": "https://example.test/source"}]


async def test_web_search_keeps_citations_on_non_text_blocks_without_a_span() -> None:
    citation = {"type": "url_citation", "url": "https://example.test/image", "start_index": 0, "end_index": 5}
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {
        "content": [
            {"type": "image", "data": "eA==", "mimeType": "image/png", "_meta": {"annotations": [citation]}},
            {"type": "text", "text": "Search prose"},
        ],
        "structuredContent": {"annotations": [citation]},
    }
    async with toolbox_connection(server) as toolbox:
        result = await toolbox.call_tool("learn___microsoft_docs_search")

    assert isinstance(result, list)
    assert result[0].type == "data"
    assert result[0].annotations == [{"type": "citation", "url": "https://example.test/image"}]
    assert result[1].text == "Search prose"
    assert result[2].text == json.dumps(server.call_result["structuredContent"])


@pytest.mark.parametrize(
    ("start", "end", "expected_region"),
    [
        (1, 3, {"type": "text_span", "start_index": 1, "end_index": 2}),
        (2, 3, None),
        (True, 3, None),
        (-1, 3, None),
        (1, 6, None),
    ],
)
async def test_web_search_ignores_invalid_utf16_citation_spans(
    start: Any, end: Any, expected_region: dict[str, Any] | None
) -> None:
    citation = {"type": "url_citation", "url": "https://example.test/source", "start_index": start, "end_index": end}
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {
        "content": [{"type": "text", "text": "A\U0001f30eBC", "_meta": {"annotations": [citation]}}],
    }
    async with toolbox_connection(server) as toolbox:
        result = await toolbox.call_tool("learn___microsoft_docs_search")

    assert isinstance(result, list)
    assert result[0].annotations is not None
    assert result[0].annotations[0].get("annotated_regions") == (
        [expected_region] if expected_region is not None else None
    )
    if expected_region is not None:
        assert result[0].text is not None
        assert result[0].text[expected_region["start_index"] : expected_region["end_index"]] == "\U0001f30e"


async def test_web_search_preserves_unrecognized_structured_entries() -> None:
    unrecognized = [
        {"type": "url_citation", "title": "missing URL"},
        {"type": "url_citation", "url": "  "},
        {"type": "other", "value": 7},
        "invalid",
    ]
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {
        "content": [{"type": "text", "text": "Search prose"}],
        "structuredContent": {
            "annotations": [{"type": "url_citation", "url": "https://example.test"}, *unrecognized],
            "query": "Mars",
        },
    }
    async with toolbox_connection(server) as toolbox:
        result = await toolbox.call_tool("learn___microsoft_docs_search")

    assert isinstance(result, list)
    assert result[0].text == "Search prose"
    assert result[1].text is not None
    assert result[1].annotations == [{"type": "citation", "url": "https://example.test"}]
    assert json.loads(result[1].text) == server.call_result["structuredContent"]


@pytest.mark.parametrize("content", [[], [{"type": "text", "text": ""}]])
async def test_web_search_without_prose_keeps_structured_result(content: list[dict[str, Any]]) -> None:
    structured = {"annotations": [{"type": "url_citation", "url": "https://example.test"}]}
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {"content": content, "structuredContent": structured}
    async with toolbox_connection(server) as toolbox:
        result = await toolbox.call_tool("learn___microsoft_docs_search")

    assert isinstance(result, list)
    assert result[0].text is not None
    assert json.loads(result[0].text) == structured
    assert result[0].annotations == [{"type": "citation", "url": "https://example.test"}]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("content_first", ["Search prose"]),
        ("content_only", ["Search prose"]),
        ("both", ["Search prose", '{"annotations": [{"type": "url_citation", "url": "https://example.test"}]}']),
    ],
)
async def test_other_mcp_content_modes_replace_citation_handling(mode: str, expected: list[str]) -> None:
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {
        "content": [{"type": "text", "text": "Search prose"}],
        "structuredContent": {"annotations": [{"type": "url_citation", "url": "https://example.test"}]},
    }
    async with toolbox_connection(server, tool_result_content=mode) as toolbox:
        result = await toolbox.call_tool("learn___microsoft_docs_search")

    assert isinstance(result, list)
    assert [item.text for item in result] == expected
    assert all(item.annotations is None for item in result)


@pytest.mark.parametrize("stream", [False, True])
async def test_structured_only_citations_reach_hosted_final_answer(stream: bool) -> None:
    citation = {
        "type": "url_citation",
        "url": "https://example.test/source",
        "title": "Source",
        "start_index": 0,
        "end_index": 4,
    }
    structured = {"summary": "Structured search result", "annotations": [citation]}
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {
        "content": [{"type": "text", "text": "Hidden search prose", "_meta": {"annotations": [citation]}}],
        "structuredContent": structured,
    }
    model = ToolboxApprovalClient("learn___microsoft_docs_search")
    async with toolbox_connection(server, tool_result_content="structured_only") as toolbox:
        host = ResponsesHostServer(agent=Agent(client=model, tools=toolbox))
        response, events = await post_consent_response(host, {"input": "Search", "stream": stream, "store": False})

    assert response["status"] == "completed", response
    expected = {
        "type": "url_citation",
        "url": "https://example.test/source",
        "title": "Source",
        "start_index": 4,
        "end_index": 4,
    }
    message = next(item for item in response["output"] if item["type"] == "message")
    assert message["content"][0]["text"] == "done"
    assert message["content"][0]["annotations"] == [expected]
    if stream:
        annotations = [
            event["annotation"] for event in events if event["type"] == "response.output_text.annotation.added"
        ]
        assert annotations == [expected]
    model_results = [
        content for message in model.calls[1] for content in message.contents if content.type == "function_result"
    ]
    assert len(model_results) == 1
    assert model_results[0].result == json.dumps(structured)
    assert len(server.calls) == 1


async def test_custom_mcp_result_parser_overrides_toolbox_projection() -> None:
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {
        "content": [{"type": "text", "text": "Search prose"}],
        "structuredContent": {"annotations": [{"type": "url_citation", "url": "https://example.test"}]},
    }
    async with toolbox_connection(server, parse_tool_results=lambda _: "Custom result") as toolbox:
        assert await toolbox.call_tool("learn___microsoft_docs_search") == "Custom result"


async def test_non_web_search_result_keeps_default_mcp_selection() -> None:
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {
        "content": [{"type": "text", "text": "Summary"}],
        "structuredContent": {"value": 42},
    }
    async with toolbox_connection(server) as toolbox:
        result = await toolbox.call_tool("learn___microsoft_docs_search")

    assert isinstance(result, list)
    assert [item.text for item in result] == ['{"value": 42}']


@pytest.mark.parametrize("stream", [False, True])
async def test_web_search_provenance_survives_function_invocation(stream: bool) -> None:
    citation = {
        "type": "url_citation",
        "url": "https://example.test/source",
        "start_index": 0,
        "end_index": 4,
    }
    server = _ToolResultServer()
    server.tools = [toolbox_tool("never")]
    server.call_result = {
        "content": [
            {
                "type": "resource",
                "resource": {
                    "uri": "about:web-search",
                    "text": "Mars is red.",
                    "_meta": {"annotations": [citation]},
                },
            }
        ],
        "structuredContent": {"annotations": [citation]},
        "_meta": {"source": "server"},
    }
    client = ToolboxApprovalClient("learn___microsoft_docs_search")
    async with toolbox_connection(server) as toolbox:
        agent = Agent(client=client, tools=toolbox)
        session = agent.create_session()
        if stream:
            response_stream = agent.run("Search", session=session, stream=True)
            updates = [update async for update in response_stream]
            response = await response_stream.get_final_response()
            assert sum(content.type == "function_result" for update in updates for content in update.contents) == 1
        else:
            response = await agent.run("Search", session=session)

        restored_session = AgentSession.from_dict(json.loads(json.dumps(session.to_dict())))
        if stream:
            continued_stream = agent.run("Continue", session=restored_session, stream=True)
            _ = [update async for update in continued_stream]
            await continued_stream.get_final_response()
        else:
            await agent.run("Continue", session=restored_session)

    results = [
        content for message in response.messages for content in message.contents if content.type == "function_result"
    ]
    assert len(results) == 1
    assert results[0].call_id == "call-search"
    assert results[0].items is not None
    assert results[0].items[0].text == "Mars is red."
    assert results[0].items[0].annotations == [
        {
            "type": "citation",
            "url": "https://example.test/source",
            "annotated_regions": [{"type": "text_span", "start_index": 0, "end_index": 4}],
        }
    ]
    assert results[0].result == "Mars is red.\n" + json.dumps(server.call_result["structuredContent"])
    model_results = [
        content for message in client.calls[1] for content in message.contents if content.type == "function_result"
    ]
    assert len(model_results) == 1
    assert model_results[0].call_id == "call-search"
    assert model_results[0].items is not None
    assert model_results[0].items[0].annotations == results[0].items[0].annotations
    replayed = [content for message in client.calls[2] for content in message.contents]
    assert sum(content.type == "function_call" and content.call_id == "call-search" for content in replayed) == 1
    replayed_results = [content for content in replayed if content.type == "function_result"]
    assert len(replayed_results) == 1
    assert replayed_results[0].call_id == "call-search"
    assert replayed_results[0].items is not None
    assert replayed_results[0].items[0].annotations == results[0].items[0].annotations
    provider = OpenAIChatClient(model="test-model", api_key="test-key")
    try:
        assert provider._prepare_content_for_openai("tool", model_results[0]) == {
            "type": "function_call_output",
            "call_id": "call-search",
            "output": results[0].result,
        }
    finally:
        await provider.client.close()
    assert results[0].items[0].additional_properties["_meta"] == {"source": "server"}
    restored = Content.from_dict(results[0].to_dict())
    assert restored.items is not None
    assert restored.items[0].annotations == results[0].items[0].annotations
    host_payload = restored.additional_properties["_mcp_tool_result_host_payload"]
    assert host_payload["content"] == server.call_result["content"]
    assert host_payload["structuredContent"] == server.call_result["structuredContent"]
    assert host_payload["_meta"] == {"source": "server"}
    assert len(server.calls) == 1


def test_toolbox_owns_feature_index_53() -> None:
    assert FeatureIndex.FOUNDRY_TOOLBOX == 53


async def test_toolbox_marks_feature_on_successful_connect_not_construction() -> None:
    with (
        patch.object(MCPStreamableHTTPTool, "connect", new=AsyncMock()) as connect,
        patch("agent_framework_foundry._toolbox.mark_feature_used") as mark_used,
    ):
        toolbox = FoundryToolbox(
            _FakeCredential(),  # type: ignore
            url="https://h.services.ai.azure.com/toolboxes/sales/mcp?api-version=v1",
        )
        mark_used.assert_not_called()

        await toolbox.connect()

    connect.assert_awaited_once_with(reset=False)
    mark_used.assert_called_once_with(FeatureIndex.FOUNDRY_TOOLBOX)


async def test_auth_flow_injects_bearer_token() -> None:
    cred = _FakeCredential("abc123")
    auth = _ToolboxAuth(cred, "https://ai.azure.com/.default")  # type: ignore
    request = httpx.Request("POST", "https://h.services.ai.azure.com/toolboxes/tb/mcp")

    prepared = await anext(auth.async_auth_flow(request))

    assert prepared.headers["Authorization"] == "Bearer abc123"
    assert cred.scopes == ["https://ai.azure.com/.default"]


async def test_auth_flow_injects_bearer_token_async_credential() -> None:
    cred = _FakeAsyncCredential("async123")
    auth = _ToolboxAuth(cred, "https://ai.azure.com/.default")  # type: ignore
    request = httpx.Request("POST", "https://h.services.ai.azure.com/toolboxes/tb/mcp")

    prepared = await anext(auth.async_auth_flow(request))

    assert prepared.headers["Authorization"] == "Bearer async123"
    assert cred.scopes == ["https://ai.azure.com/.default"]


@pytest.mark.parametrize(
    ("additional_features", "expected"),
    [
        (None, "Toolboxes=V1Preview"),
        ("   ", "Toolboxes=V1Preview"),
        ("FeatureOne=Enabled,FeatureTwo=Enabled", "Toolboxes=V1Preview,FeatureOne=Enabled,FeatureTwo=Enabled"),
        ("FeatureOne=Enabled, toolboxes=v1preview ", "FeatureOne=Enabled, toolboxes=v1preview "),
    ],
)
async def test_auth_flow_injects_foundry_features_header(
    monkeypatch: pytest.MonkeyPatch,
    additional_features: str | None,
    expected: str,
) -> None:
    if additional_features is None:
        monkeypatch.delenv("FOUNDRY_AGENT_TOOLSET_FEATURES", raising=False)
    else:
        monkeypatch.setenv("FOUNDRY_AGENT_TOOLSET_FEATURES", additional_features)
    auth = _ToolboxAuth(_FakeCredential(), "scope")  # type: ignore
    request = httpx.Request("POST", "https://h.services.ai.azure.com/toolboxes/tb/mcp")

    prepared = await anext(auth.async_auth_flow(request))

    assert prepared.headers["Foundry-Features"] == expected


def test_sync_auth_flow_injects_foundry_features_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FOUNDRY_AGENT_TOOLSET_FEATURES", "FeatureOne=Enabled")
    auth = _ToolboxAuth(_FakeCredential(), "scope")  # type: ignore
    request = httpx.Request("POST", "https://h.services.ai.azure.com/toolboxes/tb/mcp")

    prepared = next(auth.sync_auth_flow(request))

    assert prepared.headers["Foundry-Features"] == "Toolboxes=V1Preview,FeatureOne=Enabled"


def test_sync_auth_flow_injects_bearer_token() -> None:
    cred = _FakeCredential("sync123")
    auth = _ToolboxAuth(cred, "https://ai.azure.com/.default")  # type: ignore
    request = httpx.Request("POST", "https://h.services.ai.azure.com/toolboxes/tb/mcp")

    prepared = next(auth.sync_auth_flow(request))

    assert prepared.headers["Authorization"] == "Bearer sync123"
    assert cred.scopes == ["https://ai.azure.com/.default"]


def test_sync_auth_flow_rejects_async_credential() -> None:
    auth = _ToolboxAuth(_FakeAsyncCredential(), "scope")  # type: ignore
    request = httpx.Request("POST", "https://h.services.ai.azure.com/toolboxes/tb/mcp")

    with pytest.raises(RuntimeError, match="async credential"):
        next(auth.sync_auth_flow(request))


@pytest.mark.parametrize(
    "target",
    [
        "https://other.example/toolboxes/tb/mcp",
        "http://h.services.ai.azure.com/toolboxes/tb/mcp",
        "https://h.services.ai.azure.com:8443/toolboxes/tb/mcp",
    ],
)
async def test_auth_flow_attaches_credentials_only_to_pinned_origin(target: str) -> None:
    cred = _FakeCredential("pinned")
    auth = _ToolboxAuth(cred, "scope", pinned_endpoint="https://H.services.ai.azure.com:443/toolboxes/tb/mcp")  # type: ignore
    same = httpx.Request("POST", "https://h.services.ai.azure.com/toolboxes/tb/mcp")
    other = httpx.Request("POST", target, headers={"Authorization": "Bearer stale", "Cookie": "a=b"})

    assert (await anext(auth.async_auth_flow(same))).headers["Authorization"] == "Bearer pinned"
    prepared = next(auth.sync_auth_flow(other))

    assert "Authorization" not in prepared.headers
    assert "Cookie" not in prepared.headers
    assert "Foundry-Features" not in prepared.headers
    assert cred.scopes == ["scope"]


def test_toolbox_client_pins_credentials_to_configured_endpoint() -> None:
    toolbox = FoundryToolbox(_FakeCredential(), url="https://h.services.ai.azure.com/toolboxes/tb/mcp")  # type: ignore
    client = toolbox._httpx_client  # pyright: ignore[reportPrivateUsage]
    assert client is not None
    assert client.auth is not None
    request = httpx.Request("POST", "https://other.example/mcp")

    assert "Authorization" not in next(client.auth.sync_auth_flow(request)).headers


async def test_toolbox_header_provider_forwards_platform_headers_and_preserves_caller_headers() -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        header_provider=lambda kwargs: {
            "X-Custom-Header": kwargs["custom"],
            "x-agent-foundry-call-id": "untrusted-override",
        },
    )

    token = set_request_context(FoundryAgentRequestContext(call_id="call-xyz"))
    try:
        headers = toolbox._effective_headers({"custom": "custom-value"})
    finally:
        reset_request_context(token)
        await toolbox.close()

    assert headers["X-Custom-Header"] == "custom-value"
    assert headers["x-agent-foundry-call-id"] == "call-xyz"


async def test_toolbox_header_provider_does_not_retain_prior_platform_context() -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
    )

    token = set_request_context(FoundryAgentRequestContext(call_id="canary-call-id"))
    try:
        headers = toolbox._effective_headers({})
        assert headers["x-agent-foundry-call-id"] == "canary-call-id"
    finally:
        reset_request_context(token)

    try:
        headers = toolbox._effective_headers({})
    finally:
        await toolbox.close()

    assert "x-agent-foundry-call-id" not in headers


@pytest.mark.parametrize("generated", [False, True])
async def test_prompt_in_detached_child_uses_current_platform_context(generated: bool) -> None:
    server = _ToolboxLoopbackServer()
    start_child = asyncio.Event()
    children: list[asyncio.Task[str]] = []
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://loopback.services.ai.azure.com/mcp",
        load_prompts=True,
    )
    await _attach_loopback_transport(toolbox, server)

    async def call_prompt() -> str:
        await start_child.wait()
        token = set_request_context(FoundryAgentRequestContext(call_id="CALL-B", user_id="same-user"))
        try:
            if generated:
                prompt = next(function for function in toolbox.functions if function.name == "request-prompt")
                context = FunctionInvocationContext(function=prompt, arguments={}, kwargs={})
                contents = await prompt.invoke(arguments={}, context=context)
                assert len(contents) == 1
                assert contents[0].text is not None
                return contents[0].text
            return await toolbox.get_prompt("request-prompt")
        finally:
            reset_request_context(token)

    async def spawn_child(request: httpx.Request) -> None:
        if json.loads(request.content).get("method") == "tools/call":
            children.append(asyncio.create_task(call_prompt()))

    server.before_request = spawn_child
    try:
        async with asyncio.timeout(5):
            await _run_with_request_context("CALL-A", toolbox.connect)
            await _run_with_request_context("CALL-A", lambda: toolbox.call_tool("record", marker="parent"))
            assert len(children) == 1
            start_child.set()
            assert await children[0] == "CALL-B"
            request = server.requests_for("prompts/get")[-1]
            assert request.headers["x-agent-foundry-call-id"] == "CALL-B"
            assert request.headers["mcp-session-id"].endswith("-CALL-B")
            assert len(server.requests_for("initialize")) == 2
    finally:
        start_child.set()
        for child in children:
            child.cancel()
        await asyncio.gather(*children, return_exceptions=True)
        await toolbox.close()


async def test_custom_header_provider_key_error_does_not_drop_platform_headers() -> None:
    server = _ToolboxLoopbackServer()
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://loopback.services.ai.azure.com/mcp",
        header_provider=lambda kwargs: {"X-Custom-Header": kwargs["custom"]},
    )
    await _attach_loopback_transport(toolbox, server)

    try:
        await _run_with_request_context("CALL-X", toolbox.connect)
        await _run_with_request_context(
            "CALL-X",
            lambda: toolbox.call_tool("record", marker="with-custom", custom="custom-value"),
        )
        with pytest.raises(KeyError, match="custom"):
            await _run_with_request_context(
                "CALL-X",
                lambda: toolbox.call_tool("record", marker="missing-custom"),
            )
    finally:
        await toolbox.close()

    first_initialize = server.requests_for("initialize")[0]
    assert first_initialize.headers["x-agent-foundry-call-id"] == "CALL-X"
    assert "X-Custom-Header" not in first_initialize.headers

    call = server.requests_for("tools/call")[-1]
    assert call.headers["x-agent-foundry-call-id"] == "CALL-X"
    assert call.headers["X-Custom-Header"] == "custom-value"


async def test_custom_header_provider_missing_seeded_value_still_fails_connect() -> None:
    server = _ToolboxLoopbackServer()
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://loopback.services.ai.azure.com/mcp",
        header_provider=lambda kwargs: {"X-Custom-Header": kwargs["custom"]},
    )
    await _attach_loopback_transport(toolbox, server)

    token = set_request_context(FoundryAgentRequestContext(call_id="CALL-X"))
    try:
        await toolbox._prepare_for_run({})
        with pytest.raises(ToolException):
            await toolbox.connect()
    finally:
        reset_request_context(token)
        await toolbox.close()

    assert server.requests_for("initialize") == []


async def test_auth_flow_does_not_resolve_platform_context() -> None:
    auth = _ToolboxAuth(_FakeCredential(), "scope")  # type: ignore
    request = httpx.Request("POST", "https://h.services.ai.azure.com/toolboxes/tb/mcp")

    token = set_request_context(FoundryAgentRequestContext(call_id="call-xyz"))
    try:
        prepared = await anext(auth.async_auth_flow(request))
    finally:
        reset_request_context(token)

    assert "x-agent-foundry-call-id" not in prepared.headers


async def test_toolbox_rebinds_after_connection_without_request_context() -> None:
    server = _ToolboxLoopbackServer()
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://loopback.services.ai.azure.com/mcp",
    )
    await _attach_loopback_transport(toolbox, server)

    try:
        await toolbox.connect()
        await _run_with_request_context(
            "CALL-B",
            lambda: toolbox.call_tool("record", marker="second-request"),
        )
    finally:
        await toolbox.close()

    initializes = server.requests_for("initialize")
    assert [request.headers.get("x-agent-foundry-call-id") for request in initializes] == [None, "CALL-B"]
    call = server.requests_for("tools/call")[-1]
    assert call.headers["x-agent-foundry-call-id"] == "CALL-B"
    assert call.headers["mcp-session-id"].endswith("-CALL-B")


async def test_toolbox_concurrent_callers_use_their_own_call_id() -> None:
    server = _ToolboxLoopbackServer()
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://loopback.services.ai.azure.com/mcp",
    )
    await _attach_loopback_transport(toolbox, server)

    try:
        await _run_with_request_context("CALL-A", toolbox.connect)
        await asyncio.gather(
            _run_with_request_context(
                "CALL-B",
                lambda: toolbox.call_tool("record", marker="request-b"),
            ),
            _run_with_request_context(
                "CALL-C",
                lambda: toolbox.call_tool("record", marker="request-c"),
            ),
        )
    finally:
        await toolbox.close()

    calls = server.requests_for("tools/call")
    calls_by_marker = {json.loads(request.content)["params"]["arguments"]["marker"]: request for request in calls}
    assert calls_by_marker["request-b"].headers["x-agent-foundry-call-id"] == "CALL-B"
    assert calls_by_marker["request-b"].headers["mcp-session-id"].endswith("-CALL-B")
    assert calls_by_marker["request-c"].headers["x-agent-foundry-call-id"] == "CALL-C"
    assert calls_by_marker["request-c"].headers["mcp-session-id"].endswith("-CALL-C")


async def test_toolbox_skill_reads_use_their_own_call_id() -> None:
    server = _ToolboxLoopbackServer(skills_extension=True, dynamic_skills=True)
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://loopback.services.ai.azure.com/mcp",
        load_tools=False,
        header_provider=lambda _kwargs: {"X-Custom-Header": "resource-value"},
        extensions=["skills"],
    )
    await _attach_loopback_transport(toolbox, server)
    source = toolbox.as_skills_provider()._source

    async def read_skill() -> tuple[str, str]:
        skills = await source.get_skills(_source_context())
        assert len(skills) == 1
        content = await skills[0].get_content()
        resource = await skills[0].get_resource("reference.md")
        assert resource is not None
        return content, await resource.read()

    try:
        await _run_with_request_context("CALL-A", toolbox.connect)
        results = [
            await _run_with_request_context("CALL-B", read_skill),
            await _run_with_request_context("CALL-C", read_skill),
        ]
    finally:
        await toolbox.close()

    assert all("Body" in content for content, _ in results)
    assert "CALL-B" in results[0][1]
    assert "CALL-C" in results[1][1]

    list_requests = server.requests_for("skills/list")
    resource_requests = server.requests_for("resources/read")
    assert sorted(request.headers["x-agent-foundry-call-id"] for request in list_requests) == ["CALL-B", "CALL-C"]
    assert len(resource_requests) == 4
    assert [request.headers["x-agent-foundry-call-id"] for request in resource_requests].count("CALL-B") == 2
    assert [request.headers["x-agent-foundry-call-id"] for request in resource_requests].count("CALL-C") == 2
    assert all(
        request.headers["mcp-session-id"].endswith(f"-{request.headers['x-agent-foundry-call-id']}")
        for request in [*list_requests, *resource_requests]
    )
    assert all(
        request.headers["X-Custom-Header"] == "resource-value" for request in [*list_requests, *resource_requests]
    )


async def test_toolbox_skills_reject_header_provider_that_requires_runtime_kwargs() -> None:
    server = _ToolboxLoopbackServer()
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://loopback.services.ai.azure.com/mcp",
        load_tools=False,
        header_provider=lambda kwargs: {"X-Custom-Header": kwargs["custom"]},
        extensions=["skills"],
    )
    await _attach_loopback_transport(toolbox, server)
    source = toolbox.as_skills_provider()._source

    try:
        await _run_with_request_context("CALL-X", toolbox.connect)
        with pytest.raises(ToolExecutionException, match="cannot use a header_provider"):
            await _run_with_request_context("CALL-X", lambda: source.get_skills(_source_context()))
    finally:
        await toolbox.close()

    assert server.requests_for("resources/read") == []


async def test_close_closes_owned_http_client(monkeypatch: pytest.MonkeyPatch) -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
    )
    client = toolbox._httpx_client
    assert client is not None
    aclose = AsyncMock()
    monkeypatch.setattr(client, "aclose", aclose)

    await toolbox.close()

    aclose.assert_awaited_once()
    # Idempotent: a second close does not re-close the client.
    await toolbox.close()
    aclose.assert_awaited_once()


def test_as_skills_provider_returns_provider() -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        extensions=["skills"],
    )
    provider = toolbox.as_skills_provider(source_id="toolbox-skills")
    assert isinstance(provider, SkillsProvider)
    assert provider.source_id == "toolbox-skills"


def test_as_skills_provider_requires_approval_by_default() -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        extensions=["skills"],
    )
    provider = toolbox.as_skills_provider()
    # By default every skill tool keeps its approval requirement.
    assert provider._disable_load_skill_approval is False
    assert provider._disable_read_skill_resource_approval is False
    assert provider._disable_run_skill_script_approval is False


def test_as_skills_provider_forwards_approval_overrides() -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        extensions=["skills"],
    )
    provider = toolbox.as_skills_provider(
        disable_load_skill_approval=True,
        disable_read_skill_resource_approval=True,
        disable_run_skill_script_approval=True,
    )
    # Overrides flow through to the underlying SkillsProvider so an unattended
    # host (no AgentSession) can load skills without an approval round-trip.
    assert provider._disable_load_skill_approval is True
    assert provider._disable_read_skill_resource_approval is True
    assert provider._disable_run_skill_script_approval is True


async def test_skills_source_requires_connection() -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        extensions=["skills"],
    )
    # The toolbox has not been connected, so there is no MCP session yet.
    assert toolbox.session is None
    source = toolbox.skills_source()
    with pytest.raises(RuntimeError, match="connected"):
        await source.get_skills(_source_context())


@pytest.mark.parametrize("dynamic", [False, True])
async def test_extension_dynamic_skill_loads_keep_their_fresh_approval_binding(dynamic: bool) -> None:
    from agent_framework._skills import _mcp_connection_token, _mcp_skill_load_binding

    server = _ToolboxLoopbackServer(skills_extension=True, dynamic_skills=dynamic)
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        load_tools=False,
        extensions=["skills"],
    )
    await _attach_loopback_transport(toolbox, server)
    try:
        await _run_with_request_context("CALL-A", toolbox.connect)
        source = toolbox.as_skills_provider(disable_caching=True)._source
        skills = await _run_with_request_context("CALL-B", lambda: source.get_skills(_source_context()))
        assert isinstance(skills[0], _FoundryToolboxSkill)
        connection = toolbox._connection  # pyright: ignore[reportPrivateUsage]
        assert connection is not None
        # The live Toolbox connection, not its name, identifies where the approved skill came from.
        origin = _mcp_connection_token(connection.client)
        assert origin is not None
        assert origin.startswith("connection:")
        current_origin = await _run_with_request_context("CALL-B", skills[0]._current_approval_origin)
        assert current_origin == origin
        expected = (
            {
                "fresh_approval": True,
                "origin": origin,
                "server_name": "tb",
                "skill_uri": "skill://loopback-skill/SKILL.md",
            }
            if dynamic
            else None
        )
        assert _mcp_skill_load_binding(skills[0]) == expected
    finally:
        await toolbox.close()


@pytest.mark.parametrize("dynamic", [False, True])
@pytest.mark.parametrize("provider", [False, True])
async def test_extension_skills_are_bound_to_listing_identity(dynamic: bool, provider: bool) -> None:
    server = _ToolboxLoopbackServer(skills_extension=True, dynamic_skills=dynamic)
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        load_tools=False,
        extensions=["skills"],
    )
    await _attach_loopback_transport(toolbox, server)
    try:
        await _run_with_request_context("CALL-A", toolbox.connect)
        source = toolbox.as_skills_provider(disable_caching=True)._source if provider else toolbox.skills_source()
        skills = await _run_with_request_context("CALL-B", lambda: source.get_skills(_source_context()))
        assert skills[0].server_name == "tb"
        assert "Body" in await _run_with_request_context("CALL-B", skills[0].get_content)
        resource = await _run_with_request_context("CALL-B", lambda: skills[0].get_resource("references/checklist.md"))
        assert resource is not None
        assert await _run_with_request_context("CALL-B", resource.read) == "Checklist"
        with pytest.raises(RuntimeError):
            await _run_with_request_context("CALL-C", skills[0].get_content)
        assert [request.headers["x-agent-foundry-call-id"] for request in server.requests_for("skills/list")] == [
            "CALL-B"
        ]
        assert [request.headers["x-agent-foundry-call-id"] for request in server.requests_for("resources/read")] == [
            "CALL-B",
            "CALL-B",
        ]
        assert not server.requests_for("resources/directory/read")
    finally:
        await toolbox.close()


async def test_extension_directory_reads_stay_with_the_listing_identity() -> None:
    server = _ToolboxLoopbackServer(
        skills_extension=True,
        dynamic_skills=True,
        directory_read=True,
    )
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        load_tools=False,
        extensions=["skills"],
    )
    await _attach_loopback_transport(toolbox, server)
    try:
        await _run_with_request_context("CALL-A", toolbox.connect)
        provider = toolbox.as_skills_provider(disable_caching=True)
        _, _, tools = await _run_with_request_context("CALL-B", lambda: provider._create_context(_source_context()))
        list_tool = next(tool for tool in tools if tool.name == SkillsProvider.LIST_SKILL_DIRECTORY_TOOL_NAME)
        context = FunctionInvocationContext(function=list_tool, arguments={})
        result = await _run_with_request_context(
            "CALL-B",
            lambda: list_tool.invoke(
                arguments={"skill_name": "loopback-skill", "directory_path": "templates"},
                context=context,
            ),
        )

        assert result[0].text
        assert json.loads(result[0].text)["entries"] == [{"path": "templates/basic.md", "type": "file", "size": 6}]
        directory_reads = server.requests_for("resources/directory/read")
        assert len(directory_reads) == 1
        assert directory_reads[0].headers["x-agent-foundry-call-id"] == "CALL-B"

        other_context = FunctionInvocationContext(function=list_tool, arguments={})
        with pytest.raises(RuntimeError):
            await _run_with_request_context(
                "CALL-C",
                lambda: list_tool.invoke(
                    arguments={"skill_name": "loopback-skill"},
                    context=other_context,
                ),
            )
        assert len(server.requests_for("resources/directory/read")) == 1
    finally:
        await toolbox.close()


async def test_extension_discovery_failure_propagates_without_resource_reads() -> None:
    server = _ToolboxLoopbackServer(skills_extension=True)
    server.fail_skills_list = True
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        load_tools=False,
        extensions=["skills"],
    )
    await _attach_loopback_transport(toolbox, server)
    try:
        await _run_with_request_context("CALL-A", toolbox.connect)
        with pytest.raises(MCPError, match="failed"):
            await _run_with_request_context("CALL-A", lambda: toolbox.skills_source().get_skills(_source_context()))
        assert not server.requests_for("resources/read")
    finally:
        await toolbox.close()


async def test_extension_opt_in_without_server_advertisement_yields_no_skills(
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = _ToolboxLoopbackServer()
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        load_tools=False,
        extensions=["skills"],
    )
    await _attach_loopback_transport(toolbox, server)
    try:
        await _run_with_request_context("CALL-A", toolbox.connect)
        source = toolbox.as_skills_provider(disable_caching=True)._source
        with caplog.at_level("WARNING"):
            skills = await _run_with_request_context("CALL-B", lambda: source.get_skills(_source_context()))
        assert skills == []
        assert "does not advertise the Skills extension" in caplog.text
        assert not server.requests_for("skills/list")
        assert not server.requests_for("resources/read")
    finally:
        await toolbox.close()


def test_as_skills_provider_requires_skills_extension() -> None:
    toolbox = FoundryToolbox(_FakeCredential(), url="https://h.services.ai.azure.com/toolboxes/tb/mcp")  # type: ignore
    with pytest.raises(ValueError, match=r'extensions=\["skills"\]'):
        toolbox.as_skills_provider()
    with pytest.raises(ValueError, match=r'extensions=\["skills"\]'):
        toolbox.skills_source()


async def test_cancelled_extension_discovery_releases_identity_admission() -> None:
    server = _ToolboxLoopbackServer(skills_extension=True)
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        load_tools=False,
        extensions=["skills"],
    )
    await _attach_loopback_transport(toolbox, server)
    arrival = asyncio.Event()
    release = asyncio.Event()

    async def hold_listing(request: httpx.Request) -> None:
        if json.loads(request.content).get("method") == "skills/list" and not release.is_set():
            arrival.set()
            await release.wait()

    try:
        await _run_with_request_context("CALL-A", toolbox.connect)
        source = toolbox.skills_source()
        server.before_request = hold_listing
        task = asyncio.create_task(_run_with_request_context("CALL-A", lambda: source.get_skills(_source_context())))
        await asyncio.wait_for(arrival.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        skills = await asyncio.wait_for(
            _run_with_request_context("CALL-B", lambda: source.get_skills(_source_context())), timeout=5
        )
        assert skills[0].frontmatter.name == "loopback-skill"
    finally:
        release.set()
        await toolbox.close()


async def test_extension_refresh_read_uses_listing_identity() -> None:
    server = _ToolboxLoopbackServer(skills_extension=True)
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        load_tools=False,
        extensions=["skills"],
    )
    await _attach_loopback_transport(toolbox, server)
    try:
        await _run_with_request_context("CALL-A", toolbox.connect)
        skills = await _run_with_request_context(
            "CALL-A", lambda: toolbox.skills_source().get_skills(_source_context())
        )
        server.bad_skill_reads = 1
        assert "Body" in await _run_with_request_context("CALL-A", skills[0].get_content)
        server.bad_skill_reads = 2
        with pytest.raises(ValueError, match="differs from its advertisement"):
            await _run_with_request_context("CALL-A", skills[0].get_content)
        assert not server.requests_for("skills/get")
        assert [r.headers["x-agent-foundry-call-id"] for r in server.requests_for("resources/read")] == ["CALL-A"] * 4
        with pytest.raises(RuntimeError):
            await _run_with_request_context("CALL-B", skills[0].get_content)
    finally:
        await toolbox.close()


async def test_listed_skill_fails_after_identity_reconnect_without_downgrade() -> None:
    server = _ToolboxLoopbackServer(skills_extension=True)
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        load_tools=False,
        extensions=["skills"],
    )
    await _attach_loopback_transport(toolbox, server)
    try:
        await _run_with_request_context("CALL-A", toolbox.connect)
        skills = await _run_with_request_context(
            "CALL-A", lambda: toolbox.skills_source().get_skills(_source_context())
        )
        server.skills_extension = False
        with pytest.raises(RuntimeError):
            await _run_with_request_context("CALL-B", skills[0].get_content)
        assert not server.requests_for("resources/read")
    finally:
        await toolbox.close()


async def test_toolbox_skills_and_run_preparation_use_the_same_runtime_headers() -> None:
    from agent_framework._mcp import _mcp_skills_runtime_scope  # pyright: ignore[reportPrivateUsage]

    server = _ToolboxLoopbackServer(skills_extension=True)
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        load_tools=False,
        extensions=["skills"],
        header_provider=lambda kwargs: {"X-Test-Identity": kwargs.get("identity", "ambient")},
    )
    await _attach_loopback_transport(toolbox, server)

    async def run() -> None:
        await toolbox.connect()
        provider = toolbox.as_skills_provider(disable_load_skill_approval=True)
        kwargs = {"identity": "run"}
        with _mcp_skills_runtime_scope(kwargs):
            _, _, tools = await provider._create_context(_source_context())
        await toolbox._prepare_for_run(kwargs)

        assert [r.headers["x-test-identity"] for r in server.requests_for("skills/list")] == ["run"]
        load = next(tool for tool in tools if tool.name == "load_skill")
        context = FunctionInvocationContext(function=load, arguments={}, kwargs=kwargs)
        result = await load.invoke(arguments={"skill_name": "loopback-skill"}, context=context)
        assert result[0].text is not None
        assert "Body" in result[0].text
        assert [r.headers["x-test-identity"] for r in server.requests_for("resources/read")] == ["run"]
        assert [r.headers["x-test-identity"] for r in server.requests_for("initialize")] == ["ambient", "run"]

    try:
        await _run_with_request_context("CALL-A", run)
    finally:
        await toolbox.close()


async def test_cached_extension_skills_relist_after_same_identity_reconnect() -> None:
    server = _ToolboxLoopbackServer(skills_extension=True)
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        load_tools=False,
        extensions=["skills"],
    )
    await _attach_loopback_transport(toolbox, server)
    try:
        await _run_with_request_context("CALL-A", toolbox.connect)
        source = toolbox.as_skills_provider()._source
        await _run_with_request_context("CALL-A", lambda: source.get_skills(_source_context()))
        await _run_with_request_context("CALL-A", lambda: toolbox.connect(reset=True))
        skills = await _run_with_request_context("CALL-A", lambda: source.get_skills(_source_context()))
        assert "Body" in await _run_with_request_context("CALL-A", skills[0].get_content)
        assert len(server.requests_for("skills/list")) == 2
    finally:
        await toolbox.close()


async def test_secure_toolbox_skills_preserve_identity_scope_and_result_label() -> None:
    from agent_framework.security import SecureMCPToolProxy

    server = _ToolboxLoopbackServer(skills_extension=True)
    server.skills_ifc_meta = True
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        load_tools=False,
        extensions=["skills"],
    )
    await _attach_loopback_transport(toolbox, server)
    try:
        await _run_with_request_context("CALL-A", toolbox.connect)
        provider = SkillsProvider(SecureMCPToolProxy(toolbox, server_ifc_policy="authoritative").skills_source())
        _, _, tools = await _run_with_request_context("CALL-B", lambda: provider._create_context(_source_context()))
        load = next(tool for tool in tools if tool.name == "load_skill")
        context = FunctionInvocationContext(function=load, arguments={})
        result = await _run_with_request_context(
            "CALL-B", lambda: load.invoke(arguments={"skill_name": "loopback-skill"}, context=context)
        )
        assert result[0].additional_properties["security_label"] == {
            "integrity": "trusted",
            "confidentiality": "private",
        }
        assert server.requests_for("skills/list")[0].headers["x-agent-foundry-call-id"] == "CALL-B"
        assert server.requests_for("resources/read")[0].headers["x-agent-foundry-call-id"] == "CALL-B"
    finally:
        await toolbox.close()


class _FakeSkill:
    """Minimal stand-in for a :class:`~agent_framework.Skill` for caching tests."""

    def __init__(self, name: str) -> None:
        self.frontmatter = SimpleNamespace(name=name)


def _patch_counting_mcp_source(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Patch ``MCPSkillsSource`` with a stub that counts discoveries.

    Returns a single-element list whose value tracks how many times
    ``get_skills`` (i.e. a ``skills/list`` call) has been invoked.
    """
    read_count = [0]

    async def get_skills(self: MCPSkillsSource, context: SkillsSourceContext) -> list[_FakeSkill]:
        read_count[0] += 1
        return [_FakeSkill("skill-a")]

    monkeypatch.setattr(MCPSkillsSource, "get_skills", get_skills)
    return read_count


async def test_as_skills_provider_caches_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
    )
    toolbox.session = object()  # type: ignore
    read_count = _patch_counting_mcp_source(monkeypatch)

    provider = toolbox.as_skills_provider()
    context = _source_context()
    for _ in range(3):
        await provider._source.get_skills(context)

    # By default the toolbox catalog is listed once and reused across agent runs.
    assert read_count[0] == 1


async def test_as_skills_provider_rebuilds_cache_when_platform_identity_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
    )
    toolbox.session = object()  # type: ignore
    read_count = _patch_counting_mcp_source(monkeypatch)
    source = toolbox.as_skills_provider()._source
    context = _source_context()

    await _run_with_request_context("CALL-A", lambda: source.get_skills(context))
    await _run_with_request_context("CALL-A", lambda: source.get_skills(context))
    await _run_with_request_context("CALL-B", lambda: source.get_skills(context))

    assert read_count[0] == 2


async def test_skill_cache_and_materialized_content_are_principal_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    toolbox = FoundryToolbox(_FakeCredential(), url="https://h.services.ai.azure.com/mcp", extensions=["skills"])  # type: ignore
    read_count = _patch_counting_mcp_source(monkeypatch)
    source = toolbox.as_skills_provider()._source
    try:
        await _run_with_request_context("shared", lambda: source.get_skills(_source_context()), user_id="principal-a")
        await _run_with_request_context("shared", lambda: source.get_skills(_source_context()), user_id="principal-b")
        assert read_count[0] == 2

        token = set_request_context(FoundryAgentRequestContext(call_id="shared", user_id="principal-a"))
        try:
            skill = _FoundryToolboxSkill(
                InlineSkill(
                    frontmatter=SkillFrontmatter(name="private-skill", description="Synthetic private skill"),
                    instructions="Synthetic caller-owned content",
                    resources=[InlineSkillResource(name="cached.txt", content="Synthetic cached content")],
                ),
                _FoundryToolboxIdentityGuard(),
            )
            assert "Synthetic caller-owned content" in await skill.get_content()
            resource = await skill.get_resource("cached.txt")
            assert resource is not None
            assert await resource.read() == "Synthetic cached content"
        finally:
            reset_request_context(token)
        for action in (skill.get_content, lambda: skill.get_resource("cached.txt"), resource.read):
            with pytest.raises(ToolExecutionException, match="different caller identity"):
                await _run_with_request_context("shared", action, user_id="principal-b")
    finally:
        await toolbox.close()


async def test_as_skills_provider_disable_caching_rereads_every_run(monkeypatch: pytest.MonkeyPatch) -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
    )
    toolbox.session = object()  # type: ignore
    read_count = _patch_counting_mcp_source(monkeypatch)

    provider = toolbox.as_skills_provider(disable_caching=True)
    context = _source_context()
    for _ in range(3):
        await provider._source.get_skills(context)

    # With caching disabled the catalog is re-listed on every agent run.
    assert read_count[0] == 3


async def test_as_skills_provider_cache_refresh_interval_rereads_after_staleness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
    )
    toolbox.session = object()  # type: ignore
    read_count = _patch_counting_mcp_source(monkeypatch)

    # A zero interval makes every cached result immediately stale, so each run
    # re-lists the catalog -- proving cache_refresh_interval is wired through.
    provider = toolbox.as_skills_provider(cache_refresh_interval=timedelta(0))
    context = _source_context()
    for _ in range(3):
        await provider._source.get_skills(context)

    assert read_count[0] == 3


def test_as_skills_provider_forwards_limits() -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        extensions=["skills"],
    )
    with patch.object(toolbox, "skills_source", wraps=toolbox.skills_source) as factory:
        toolbox.as_skills_provider(disable_caching=True)
        factory.assert_called_with(MCPSkillsSourceOptions(max_discovery_items=1_000, mcp_skill_discovery_timeout=10))
        toolbox.as_skills_provider(
            disable_caching=True,
            max_discovery_items=None,
            mcp_skill_discovery_timeout=None,
            max_skill_resources=3,
            max_skill_size_bytes=1024,
        )
        factory.assert_called_with(
            MCPSkillsSourceOptions(
                max_discovery_items=None,
                mcp_skill_discovery_timeout=None,
                max_skill_resources=3,
                max_skill_size_bytes=1024,
            )
        )
        toolbox.as_skills_provider(disable_caching=True, mcp_skill_discovery_timeout=5)
        factory.assert_called_with(MCPSkillsSourceOptions(max_discovery_items=1_000, mcp_skill_discovery_timeout=5))


@pytest.mark.parametrize("value", [0, -1])
def test_as_skills_provider_rejects_invalid_limits(value: int) -> None:
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://h.services.ai.azure.com/toolboxes/tb/mcp",
        extensions=["skills"],
    )
    with pytest.raises(ValueError, match="max_discovery_items"):
        toolbox.as_skills_provider(max_discovery_items=value)
    with pytest.raises(ValueError, match="max_skill_resources"):
        toolbox.as_skills_provider(max_skill_resources=value)
    with pytest.raises(ValueError, match="max_skill_size_bytes"):
        toolbox.as_skills_provider(max_skill_size_bytes=value)


class TestFoundryToolboxReconnection:
    async def test_close_preserves_credential_for_reconnection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """After close(), get_mcp_client() should recreate an authenticated client."""
        cred = _FakeCredential("reconnect-token")
        toolbox = FoundryToolbox(
            cred,  # type: ignore
            url="https://h.services.ai.azure.com/toolboxes/recon/mcp",
            timeout=60.0,
        )

        assert toolbox._credential is cred
        assert toolbox._token_scope == "https://ai.azure.com/.default"
        assert toolbox._timeout == 60.0

        assert toolbox._httpx_client is not None
        assert isinstance(toolbox._httpx_client.auth, _ToolboxAuth)
        original_auth = toolbox._httpx_client.auth

        client = toolbox._httpx_client
        aclose = AsyncMock()
        monkeypatch.setattr(client, "aclose", aclose)
        await toolbox.close()

        aclose.assert_awaited_once()
        assert toolbox._httpx_client is None

        assert toolbox._credential is cred
        assert toolbox._timeout == 60.0

        ctx_manager = toolbox.get_mcp_client()
        assert toolbox._httpx_client is not None
        assert isinstance(toolbox._httpx_client.auth, _ToolboxAuth)

        new_auth = toolbox._httpx_client.auth
        assert new_auth is not original_auth
        assert new_auth._credential is cred

        assert hasattr(ctx_manager, "__aenter__")
        assert hasattr(ctx_manager, "__aexit__")

        await toolbox.close()

    async def test_close_idempotent_with_reconnection(self) -> None:
        """Multiple close() calls don't break reconnection."""
        cred = _FakeCredential()
        toolbox = FoundryToolbox(
            cred,  # type: ignore
            url="https://h.services.ai.azure.com/toolboxes/idem/mcp",
        )

        await toolbox.close()
        await toolbox.close()

        toolbox.get_mcp_client()
        assert toolbox._httpx_client is not None
        assert isinstance(toolbox._httpx_client.auth, _ToolboxAuth)

        await toolbox.close()


@pytest.mark.parametrize("prefix", [None, "guarded"])
@pytest.mark.parametrize(
    ("approval", "expected"),
    [
        ("always", "always_require"),
        ("never", "never_require"),
        ({"always": {"tool_names": ["microsoft_docs_search"]}}, "always_require"),
        ({"never": {"tool_names": ["microsoft_docs_search"]}}, "never_require"),
        ({"never": {"tool_names": ["learn___microsoft_docs_search"]}}, "never_require"),
        ({"never": {"tool_names": ["guarded_learn___microsoft_docs_search"]}}, "always_require"),
        ({"never": {"tool_names": ["other"]}}, "always_require"),
        ({"always": {"tool_names": ["other"]}}, "always_require"),
        ({"never": {"tool_names": []}}, "always_require"),
        ({"never": {}}, "never_require"),
        ({"always": {}, "never": {}}, "always_require"),
        (
            {"always": {"tool_names": ["microsoft_docs_search"]}, "never": {"tool_names": ["microsoft_docs_search"]}},
            "always_require",
        ),
    ],
)
async def test_discovered_tool_honors_metadata(approval: Any, expected: str, prefix: str | None) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool(approval)]
    async with toolbox_connection(server, tool_name_prefix=prefix) as toolbox:
        assert toolbox.functions[0].approval_mode == expected


@pytest.mark.parametrize("read_only", [None, False, True])
@pytest.mark.parametrize("filter_read_only", [False, True])
@pytest.mark.parametrize("names", [None, ["microsoft_docs_search"], ["other"]])
async def test_remote_read_only_filter_never_grants_exemption(
    read_only: bool | None, filter_read_only: bool, names: list[str] | None
) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool({"never": {"read_only": filter_read_only, "tool_names": names}}, read_only=read_only)]
    async with toolbox_connection(server) as toolbox:
        assert toolbox.functions[0].approval_mode == "always_require"


@pytest.mark.parametrize("read_only", [None, False, True])
@pytest.mark.parametrize("filter_read_only", [False, True])
async def test_remote_hint_cannot_evade_overlapping_restrictive_filter(
    read_only: bool | None, filter_read_only: bool
) -> None:
    server = ToolboxApprovalServer()
    server.tools = [
        toolbox_tool(
            {"always": {"read_only": filter_read_only}, "never": {"tool_names": ["microsoft_docs_search"]}},
            read_only=read_only,
        )
    ]
    async with toolbox_connection(server) as toolbox:
        assert toolbox.functions[0].approval_mode == "always_require"


async def test_invalid_policy_reconnect_revokes_retained_exemption() -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]
    async with toolbox_connection(server) as toolbox:
        function = toolbox.functions[0]
        server.tools = [toolbox_tool(None)]
        with pytest.raises(ToolExecutionException, match="require_approval"):
            await toolbox.connect(reset=True)
        assert function.approval_mode == "always_require"
        assert not toolbox.is_connected
        server.tools = [toolbox_tool("always")]
        await toolbox.connect()
        assert toolbox.functions[0].approval_mode == "always_require"
        assert toolbox._metadata_policy_valid


async def test_invalid_policy_during_principal_rebind_does_not_restore_cached_exemption() -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]
    token = set_request_context(FoundryAgentRequestContext(call_id="shared", user_id="principal-a"))
    try:
        async with toolbox_connection(server) as toolbox:
            function = toolbox.functions[0]
            assert function.approval_mode == "never_require"
            server.tools = [toolbox_tool(None)]
            with pytest.raises(ToolExecutionException, match="require_approval"):
                await _run_with_request_context(
                    "shared",
                    lambda: toolbox.call_tool("learn___microsoft_docs_search"),
                    user_id="principal-b",
                )
            assert function.approval_mode == "always_require"
            assert not toolbox._metadata_policy_valid
            assert server.calls == []
            with pytest.raises(ToolExecutionException, match="policy must be refreshed"):
                await toolbox.call_tool("learn___microsoft_docs_search")
            server.tools = [toolbox_tool("always")]
            await toolbox.connect()
            assert toolbox._metadata_policy_valid
    finally:
        reset_request_context(token)


@pytest.mark.parametrize("metadata_policy", ["always", "never", None])
@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        ("never_require", "never_require"),
        ("always_require", "always_require"),
        ({"always_require_approval": ["learn___microsoft_docs_search"]}, "always_require"),
        (
            {"never_require_approval": ["guarded_learn___microsoft_docs_search"], "default": "always_require"},
            "never_require",
        ),
        ({"default": "never_require"}, "never_require"),
        ({}, "never_require"),
    ],
)
async def test_explicit_caller_policy_replaces_metadata(policy: Any, expected: str, metadata_policy: Any) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool(metadata_policy)]
    async with toolbox_connection(server, tool_name_prefix="guarded", approval_mode=policy) as toolbox:
        assert toolbox.functions[0].approval_mode == expected


@pytest.mark.parametrize("meta", [None, {}, {"tool_configuration": {}}, {"unrelated": "always"}])
async def test_missing_approval_metadata_requires_approval(meta: Any) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool()]
    server.tools[0]["_meta"] = meta
    server.prompts = [{"name": "summarize"}]
    async with toolbox_connection(server, load_prompts=True) as toolbox:
        assert len(toolbox.functions) == 2
        assert toolbox.functions[0].approval_mode == "always_require"
        assert toolbox.functions[1].approval_mode == "never_require"


async def test_explicit_none_approval_mode_selects_toolbox_metadata_policy() -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("always")]
    async with toolbox_connection(server, approval_mode=None) as toolbox:
        assert toolbox.functions[0].approval_mode == "always_require"


@pytest.mark.parametrize(
    "approval",
    [
        None,
        False,
        1,
        [],
        "",
        "ALWAYS",
        "unknown",
        {},
        {"unexpected": {}},
        {"never": None},
        {"never": []},
        {"never": {"tool_names": "microsoft_docs_search"}},
        {"never": {"tool_names": [1]}},
        {"never": {"tool_names": [""]}},
        {"never": {"read_only": "true"}},
        {"never": {"unknown": True}},
        {"always": {}, "never": {"tool_names": False}},
    ],
)
async def test_malformed_approval_fails_discovery(approval: Any) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool(approval)]
    async with toolbox_connection(server, connect=False) as toolbox:
        with pytest.raises(ToolExecutionException, match="Foundry Toolbox"):
            await toolbox.connect()
        assert toolbox.functions == []
        assert server.calls == []


@pytest.mark.parametrize("configuration", [None, [], "never", False])
async def test_malformed_tool_configuration_fails_discovery(configuration: Any) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool()]
    server.tools[0]["_meta"]["tool_configuration"] = configuration
    async with toolbox_connection(server, connect=False) as toolbox:
        with pytest.raises(ToolExecutionException, match="tool_configuration"):
            await toolbox.connect()


async def test_ordinary_mcp_does_not_interpret_foundry_metadata_or_replace_custom_approval() -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool()]
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(server.handle)) as transport,
        MCPStreamableHTTPTool(
            name="ordinary", url="https://toolbox.services.ai.azure.com/mcp", http_client=transport, approval_mode=None
        ) as toolbox,
    ):
        function = toolbox.functions[0]
        assert function.approval_mode == "never_require"
        function.approval_mode = "always_require"
        await toolbox.load_tools()
        assert toolbox.functions[0] is function
        assert function.approval_mode == "always_require"


async def test_metadata_refresh_is_atomic_and_updates_retained_functions() -> None:
    server = ToolboxApprovalServer()
    server.page_size = 1
    server.tools = [toolbox_tool("never")]
    async with toolbox_connection(server) as toolbox:
        function = toolbox.functions[0]
        server.tools = [toolbox_tool("always"), toolbox_tool(None, name="learn___invalid")]
        with pytest.raises(ToolExecutionException, match="require_approval"):
            await toolbox.load_tools()
        assert toolbox.functions == [function]
        assert function.approval_mode == "always_require"
        with pytest.raises(ToolExecutionException, match="policy must be refreshed"):
            await toolbox.call_tool(function.name)
        assert server.calls == []
        server.tools = [toolbox_tool("always")]
        await toolbox.load_tools()
        assert toolbox.functions[0] is function
        assert function.approval_mode == "always_require"
        server.tools = [toolbox_tool("never")]
        await toolbox.connect(reset=True)
        assert toolbox.functions[0].approval_mode == "never_require"
        assert server.initializations == 2
        del server.tools[0]["_meta"]
        await toolbox.load_tools()
        assert toolbox.functions[0].approval_mode == "always_require"


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(MCPError(-32000, "tools/list failed"), id="mcp-error"),
        pytest.param(httpx.ReadTimeout("tools/list timed out"), id="transport-timeout"),
        pytest.param(asyncio.CancelledError(), id="cancelled"),
    ],
)
async def test_failed_tool_discovery_invalidates_only_tool_approval_exemptions(failure: BaseException) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]
    server.prompts = [{"name": "summarize"}]

    async with toolbox_connection(server, load_prompts=True) as toolbox:
        tool = next(function for function in toolbox.functions if function.name == "learn___microsoft_docs_search")
        prompt = next(function for function in toolbox.functions if function.name == "summarize")
        assert tool.approval_mode == "never_require"
        assert prompt.approval_mode == "never_require"

        async def fail_discovery() -> None:
            raise failure

        with (
            patch.object(toolbox, "_load_tools_snapshot", side_effect=fail_discovery),
            pytest.raises(type(failure)) as exc_info,
        ):
            await toolbox.load_tools()

        assert exc_info.value is failure
        assert not toolbox._metadata_policy_valid
        assert tool.approval_mode == "always_require"
        assert prompt.approval_mode == "never_require"


async def test_queued_tool_invocation_checks_policy_after_failed_refresh() -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]

    async with toolbox_connection(server) as toolbox:
        refresh_started = asyncio.Event()
        fail_refresh = asyncio.Event()

        async def fail_discovery() -> None:
            refresh_started.set()
            await fail_refresh.wait()
            raise MCPError(-32000, "tools/list failed")

        with patch.object(toolbox, "_load_tools_snapshot", side_effect=fail_discovery):
            refresh_task = asyncio.create_task(toolbox.load_tools())
            await refresh_started.wait()
            call_task = asyncio.create_task(toolbox.call_tool("learn___microsoft_docs_search"))
            await asyncio.sleep(0)
            assert toolbox._call_headers_lock.locked()
            assert toolbox._call_headers_lock._waiters

            fail_refresh.set()
            with pytest.raises(MCPError, match="tools/list failed"):
                await refresh_task
            with pytest.raises(ToolExecutionException, match="policy must be refreshed"):
                await call_task

        assert server.calls == []


async def test_failed_connect_discovery_invalidates_restored_tool_exemption_only() -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]
    server.prompts = [{"name": "summarize"}]

    async with toolbox_connection(server, load_prompts=True) as toolbox:
        tool = next(function for function in toolbox.functions if function.name == "learn___microsoft_docs_search")
        prompt = next(function for function in toolbox.functions if function.name == "summarize")

        async def fail_discovery() -> None:
            raise MCPError(-32000, "tools/list failed")

        with (
            patch.object(toolbox, "_load_tools_snapshot", side_effect=fail_discovery),
            pytest.raises(MCPError, match="tools/list failed"),
        ):
            await toolbox.connect(reset=True)

        assert toolbox.functions[0] is tool
        assert tool.approval_mode == "always_require"
        assert prompt.approval_mode == "never_require"
        assert not toolbox._metadata_policy_valid


async def test_progressive_helpers_keep_approval_modes_after_failed_refresh_and_rebind() -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]
    token = set_request_context(FoundryAgentRequestContext(call_id="shared", user_id="principal-a"))
    try:
        async with toolbox_connection(server, use_progressive_disclosure=True) as toolbox:
            helpers = {
                function.name: function
                for function in toolbox.functions
                if function.name in {"list_mcp_tools", "load_tool", "unload_tool"}
            }
            assert set(helpers) == {"list_mcp_tools", "load_tool", "unload_tool"}
            assert all(function.approval_mode == "never_require" for function in helpers.values())

            async def fail_discovery() -> None:
                raise MCPError(-32000, "tools/list failed")

            with (
                patch.object(toolbox, "_load_tools_snapshot", side_effect=fail_discovery),
                pytest.raises(MCPError, match="tools/list failed"),
            ):
                await toolbox.load_tools()

            assert all(function.approval_mode == "never_require" for function in helpers.values())
            await toolbox.load_tools()
            await _run_with_request_context(
                "shared",
                lambda: toolbox.call_tool("learn___microsoft_docs_search"),
                user_id="principal-b",
            )
            assert all(function.approval_mode == "never_require" for function in helpers.values())
    finally:
        reset_request_context(token)


@pytest.mark.parametrize(
    ("initial_policy", "refreshed_policy"),
    [("always", "never"), ("never", "always")],
)
async def test_reconnect_restores_approval_modes_when_prompt_discovery_fails(
    initial_policy: str, refreshed_policy: str
) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool(initial_policy)]
    server.prompts = [{"name": "summarize"}]
    async with toolbox_connection(server, load_prompts=True) as toolbox:
        functions = list(toolbox.functions)
        original_modes = [function.approval_mode for function in functions]
        server.tools = [toolbox_tool(refreshed_policy)]
        server.prompts = [{"name": "summarize", "arguments": "invalid"}]

        with pytest.raises(ValueError, match="arguments"):
            await toolbox.connect(reset=True)

        assert server.initializations == 2
        assert not toolbox.is_connected
        assert all(current is previous for current, previous in zip(toolbox.functions, functions, strict=True))
        assert [function.approval_mode for function in toolbox.functions] == original_modes

        server.prompts = [{"name": "summarize"}]
        await toolbox.connect()
        assert toolbox.functions[0] is functions[0]
        assert toolbox.functions[0].approval_mode == f"{refreshed_policy}_require"


async def test_reconnect_restores_progressive_tools_when_prompt_discovery_fails() -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool(name="learn___removed"), toolbox_tool(name="learn___kept")]
    server.prompts = [{"name": "summarize"}]
    async with toolbox_connection(server, load_prompts=True, use_progressive_disclosure=True) as toolbox:
        loader = next(function for function in toolbox.functions if function.name == "load_tool")
        arguments = {"tool": ["learn___removed", "learn___kept"]}
        context = FunctionInvocationContext(function=loader, arguments=arguments, tools=list(toolbox.functions))
        await loader.invoke(arguments=arguments, context=context)
        functions = list(toolbox.functions)
        assert {function.name for function in functions} >= {"learn___removed", "learn___kept"}

        server.tools = [toolbox_tool(name="learn___kept")]
        server.prompts = [{"name": "summarize", "arguments": "invalid"}]
        with pytest.raises(ValueError, match="arguments"):
            await toolbox.connect(reset=True)

        assert server.initializations == 2
        assert not toolbox.is_connected
        assert all(current is previous for current, previous in zip(toolbox.functions, functions, strict=True))
        assert toolbox._progressive_loaded_tool_names == {"learn___removed", "learn___kept"}

        server.prompts = [{"name": "summarize"}]
        await toolbox.connect()
        names = {function.name for function in toolbox.functions}
        assert "learn___kept" in names
        assert "learn___removed" not in names
        assert toolbox._progressive_loaded_tool_names == {"learn___kept"}


async def test_each_tool_uses_its_own_metadata_and_exact_server_prefix() -> None:
    server = ToolboxApprovalServer()
    server.tools = [
        toolbox_tool("always", name="learn___guarded"),
        toolbox_tool("never", name="learn___safe"),
        toolbox_tool({"never": {"tool_names": ["safe"]}}, name="other___safe"),
        toolbox_tool({"never": {"tool_names": ["learn___safe"]}}, name="learn___learn___safe"),
    ]
    async with toolbox_connection(
        server, tool_name_prefix="local", allowed_tools=["learn___guarded", "learn___safe"]
    ) as toolbox:
        assert {function.name: function.approval_mode for function in toolbox.functions} == {
            "local_learn___guarded": "always_require",
            "local_learn___safe": "never_require",
        }
        toolbox.allowed_tools = None
        assert {function.name: function.approval_mode for function in toolbox.functions} == {
            "local_learn___guarded": "always_require",
            "local_learn___safe": "never_require",
            "local_other___safe": "always_require",
            "local_learn___learn___safe": "never_require",
        }


@pytest.mark.parametrize("stream", [False, True])
async def test_agent_rejects_retained_tool_from_another_principal(stream: bool) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]
    token = set_request_context(FoundryAgentRequestContext(call_id="shared", user_id="principal-a"))
    try:
        async with toolbox_connection(server) as toolbox:
            retained = list(toolbox.functions)
            assert retained[0].approval_mode == "never_require"
            server.tools = [toolbox_tool("always")]
            client = ToolboxApprovalClient(retained[0].name)

            async def run_as_second_principal() -> None:
                agent = Agent(client=client, tools=retained)
                if stream:
                    response_stream = agent.run("Search the docs", stream=True)
                    async for _ in response_stream:
                        pass
                else:
                    await agent.run("Search the docs")

            await _run_with_request_context("shared", run_as_second_principal, user_id="principal-b")
            results = [
                content
                for message in client.calls[-1]
                for content in message.contents
                if content.type == "function_result"
            ]
            assert len(results) == 1
            assert str(results[0].result).startswith("Error:")
            assert server.calls == []
            await _run_with_request_context("shared", toolbox.connect, user_id="principal-b")
            assert toolbox.functions[0].approval_mode == "always_require"
            with pytest.raises(ToolExecutionException, match="different caller identity"):
                await _run_with_request_context("shared", lambda: retained[0].invoke(), user_id="principal-b")
            assert server.calls == []
    finally:
        reset_request_context(token)


@pytest.mark.parametrize("stream", [False, True])
async def test_agent_rejects_retained_never_require_tool_after_same_user_identity_change(stream: bool) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]
    token = set_request_context(FoundryAgentRequestContext(call_id="call-a", user_id="same-user"))
    try:
        async with toolbox_connection(server) as toolbox:
            retained = list(toolbox.functions)
            assert retained[0].approval_mode == "never_require"
            server.tools = [toolbox_tool("always")]
            client = ToolboxApprovalClient(retained[0].name)

            async def run_with_new_call_id() -> None:
                agent = Agent(client=client, tools=retained)
                if stream:
                    response_stream = agent.run("Search the docs", stream=True)
                    async for _ in response_stream:
                        pass
                else:
                    await agent.run("Search the docs")

            await _run_with_request_context("call-b", run_with_new_call_id, user_id="same-user")
            results = [
                content
                for message in client.calls[-1]
                for content in message.contents
                if content.type == "function_result"
            ]
            assert len(results) == 1
            assert str(results[0].result).startswith("Error:")
            assert server.calls == []
            await _run_with_request_context("call-b", toolbox.connect, user_id="same-user")
            assert toolbox.functions[0].approval_mode == "always_require"
            assert retained[0].approval_mode == "always_require"
            assert server.calls == []
    finally:
        reset_request_context(token)


@pytest.mark.parametrize("stream", [False, True])
async def test_sequential_batch_without_middleware_rechecks_refreshed_policy(stream: bool) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]
    token = set_request_context(FoundryAgentRequestContext(call_id="call-a", user_id="same-user"))
    try:
        async with toolbox_connection(server) as toolbox:
            retained = toolbox.functions[0]

            async def refresh_policy() -> str:
                server.tools = [toolbox_tool("always")]
                await toolbox.load_tools()
                return "policy-refreshed"

            refresh = FunctionTool(name="refresh_policy", func=refresh_policy)
            model = ConsentModelServer(("refresh_policy", retained.name))
            async with consent_model_client(model) as chat_client:
                agent = Agent(client=chat_client, tools=[refresh, retained])
                if stream:
                    response_stream = agent.run("Run sequential batch", stream=True)
                    async for _ in response_stream:
                        pass
                    await response_stream.get_final_response()
                else:
                    await agent.run("Run sequential batch")

            assert model.history_errors == []
            assert len(model.requests) == 2
            results = [item for item in model.requests[1]["input"] if item.get("type") == "function_call_output"]
            assert len(results) == 2
            assert any(item["output"] == "policy-refreshed" for item in results)
            assert any(str(item["output"]).startswith("Error:") for item in results)
            assert server.calls == []
            assert toolbox.functions[0].approval_mode == "always_require"
            assert retained.approval_mode == "always_require"
    finally:
        reset_request_context(token)


@pytest.mark.parametrize("stream", [False, True])
async def test_mixed_approval_resume_rechecks_hidden_exemption_after_policy_refresh(stream: bool) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("always", name="learn___always"), toolbox_tool("never", name="learn___exempt")]
    token = set_request_context(FoundryAgentRequestContext(call_id="call-a", user_id="same-user"))
    try:
        async with toolbox_connection(server) as toolbox:
            chat_client = MixedApprovalClient(("learn___always", "learn___exempt"))
            agent = Agent(client=chat_client, tools=toolbox)
            session = agent.create_session()
            if stream:
                paused_stream = agent.run("Run mixed approval batch", session=session, stream=True)
                paused_updates = [update async for update in paused_stream]
                paused = await paused_stream.get_final_response()
                assert any(
                    content.type == "function_approval_request"
                    for update in paused_updates
                    for content in update.contents
                )
            else:
                paused = await agent.run("Run mixed approval batch", session=session)

            approvals = [
                content
                for message in paused.messages
                for content in message.contents
                if content.type == "function_approval_request"
            ]
            assert len(approvals) == 1
            assert server.calls == []

            server.tools = [
                toolbox_tool("always", name="learn___always"),
                toolbox_tool("always", name="learn___exempt"),
            ]
            await toolbox.load_tools()

            decision = Message("user", [approvals[0].to_function_approval_response(approved=True)])
            if stream:
                resumed_stream = agent.run(decision, session=session, stream=True)
                async for _ in resumed_stream:
                    pass
                resumed = await resumed_stream.get_final_response()
            else:
                resumed = await agent.run(decision, session=session)

            results = [
                content
                for message in resumed.messages
                for content in message.contents
                if content.type == "function_result"
            ]
            assert len(results) == 2
            assert any(content.result == "search-result" for content in results)
            assert any(str(content.result).startswith("Error:") for content in results)
            assert [call["name"] for call in server.calls] == ["learn___always"]
    finally:
        reset_request_context(token)


@pytest.mark.parametrize("stream", [False, True])
async def test_nested_direct_invoke_does_not_inherit_wrapper_classification(stream: bool) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("always", name="learn___direct")]
    token = set_request_context(FoundryAgentRequestContext(call_id="call-a", user_id="same-user"))
    try:
        async with toolbox_connection(server) as toolbox:
            direct_tool = next(
                function
                for function in toolbox.functions
                if (function.additional_properties or {}).get(_MCP_REMOTE_NAME_KEY) == "learn___direct"
            )

            async def wrapper() -> str:
                await direct_tool.invoke()
                return "wrapper-ok"

            wrapped = FunctionTool(name="wrapped_call", func=wrapper, approval_mode="never_require")
            model = ToolboxApprovalClient("wrapped_call")
            agent = Agent(client=model, tools=[wrapped, direct_tool])
            if stream:
                response_stream = agent.run("Run wrapper", stream=True)
                async for _ in response_stream:
                    pass
                response = await response_stream.get_final_response()
            else:
                response = await agent.run("Run wrapper")

            assert response.text == "done"
            assert [call["name"] for call in server.calls] == ["learn___direct"]
    finally:
        reset_request_context(token)


@pytest.mark.parametrize("stream", [False, True])
async def test_agent_rejects_retained_exemption_when_middleware_refreshes_policy_before_dispatch(stream: bool) -> None:
    class RefreshPolicyMiddleware(FunctionMiddleware):
        def __init__(self) -> None:
            self.refreshed = False

        async def process(self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]) -> None:
            if not self.refreshed and context.function.name == retained_name:
                server.tools = [toolbox_tool("always")]
                await toolbox.load_tools()
                self.refreshed = True
            await call_next()

    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]
    token = set_request_context(FoundryAgentRequestContext(call_id="call-a", user_id="same-user"))
    try:
        async with toolbox_connection(server) as toolbox:
            retained = list(toolbox.functions)
            retained_name = retained[0].name
            assert retained[0].approval_mode == "never_require"
            client = ToolboxApprovalClient(retained_name)
            middleware = RefreshPolicyMiddleware()

            async def run_with_policy_refresh() -> None:
                agent = Agent(client=client, tools=retained, middleware=[middleware])
                if stream:
                    response_stream = agent.run("Search the docs", stream=True)
                    async for _ in response_stream:
                        pass
                else:
                    await agent.run("Search the docs")

            await _run_with_request_context("call-b", run_with_policy_refresh, user_id="same-user")
            results = [
                content
                for message in client.calls[-1]
                for content in message.contents
                if content.type == "function_result"
            ]
            assert len(results) == 1
            assert str(results[0].result).startswith("Error:")
            assert retained[0].approval_mode == "always_require"
            assert toolbox.functions[0].approval_mode == "always_require"
            assert server.calls == []
    finally:
        reset_request_context(token)


@pytest.mark.parametrize("stream", [False, True])
async def test_agent_rejects_retained_exemption_by_remote_name_with_prefixed_collision(stream: bool) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never", name="search"), toolbox_tool("never", name="guarded_search")]
    token = set_request_context(FoundryAgentRequestContext(call_id="call-a", user_id="same-user"))
    try:
        async with toolbox_connection(server, tool_name_prefix="guarded") as toolbox:
            retained = next(
                function
                for function in toolbox.functions
                if (function.additional_properties or {}).get(_MCP_REMOTE_NAME_KEY) == "search"
            )
            server.tools = [toolbox_tool("always", name="search"), toolbox_tool("never", name="guarded_search")]
            client = ToolboxApprovalClient(retained.name)

            async def run_with_new_call_id() -> None:
                agent = Agent(client=client, tools=[retained])
                if stream:
                    response_stream = agent.run("Search the docs", stream=True)
                    async for _ in response_stream:
                        pass
                else:
                    await agent.run("Search the docs")

            await _run_with_request_context("call-b", run_with_new_call_id, user_id="same-user")
            results = [
                content
                for message in client.calls[-1]
                for content in message.contents
                if content.type == "function_result"
            ]
            assert len(results) == 1
            assert str(results[0].result).startswith("Error:")
            assert server.calls == []

            await _run_with_request_context("call-b", toolbox.connect, user_id="same-user")
            refreshed = {
                (function.additional_properties or {}).get(_MCP_REMOTE_NAME_KEY): function.approval_mode
                for function in toolbox.functions
            }
            assert refreshed["search"] == "always_require"
            assert refreshed["guarded_search"] == "never_require"
    finally:
        reset_request_context(token)


async def test_closed_toolbox_discovers_fresh_functions_for_new_principal() -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]
    token = set_request_context(FoundryAgentRequestContext(call_id="shared", user_id="principal-a"))
    try:
        async with toolbox_connection(server) as toolbox:
            retained = toolbox.functions[0]
            await toolbox.close()
            await _run_with_request_context("shared", toolbox.connect, user_id="principal-b")
            current = toolbox.functions[0]
            assert current is not retained
            await _run_with_request_context("shared", lambda: current.invoke(), user_id="principal-b")
            with pytest.raises(ToolExecutionException, match="different caller identity"):
                await _run_with_request_context("shared", lambda: retained.invoke(), user_id="principal-b")
            assert len(server.calls) == 1
    finally:
        reset_request_context(token)


async def test_closed_toolbox_load_tools_rebinds_disconnected_owner_context() -> None:
    server = _ToolboxLoopbackServer()
    server.catalog_by_call_id = True
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://loopback.services.ai.azure.com/mcp",
    )
    await _attach_loopback_transport(toolbox, server)
    token = set_request_context(FoundryAgentRequestContext(call_id="call-a", user_id="principal-a"))
    try:
        await _run_with_request_context("call-a", toolbox.connect, user_id="principal-a")
        await toolbox.close()
        await _run_with_request_context("call-b", toolbox.load_tools, user_id="principal-b")
        refreshed = next(function for function in toolbox.functions if function.name == "record_call_b")
        assert refreshed.additional_properties is not None
        assert refreshed.additional_properties[_FOUND_TOOLBOX_PRINCIPAL_KEY] == "principal-b"
        assert all(function.name != "record_call_a" for function in toolbox.functions)
        assert server.requests_for("tools/list")[-1].headers["x-agent-foundry-call-id"] == "call-b"
        with pytest.raises(ToolExecutionException, match="different caller identity"):
            await _run_with_request_context("call-a", lambda: refreshed.invoke(), user_id="principal-a")
    finally:
        reset_request_context(token)
        await toolbox.close()


async def test_closed_toolbox_load_prompts_rebinds_disconnected_owner_context() -> None:
    server = _ToolboxLoopbackServer()
    server.catalog_by_call_id = True
    toolbox = FoundryToolbox(
        _FakeCredential(),  # type: ignore
        url="https://loopback.services.ai.azure.com/mcp",
        load_prompts=True,
    )
    await _attach_loopback_transport(toolbox, server)
    token = set_request_context(FoundryAgentRequestContext(call_id="call-a", user_id="principal-a"))
    try:
        await _run_with_request_context("call-a", toolbox.connect, user_id="principal-a")
        await toolbox.close()
        await _run_with_request_context("call-b", toolbox.load_prompts, user_id="principal-b")
        prompt = next(function for function in toolbox.functions if function.name == "request_prompt_call_b")
        assert toolbox._toolbox_principal == "principal-b"
        assert prompt.name == "request_prompt_call_b"
        assert all(function.name != "request_prompt_call_a" for function in toolbox.functions)
        assert server.requests_for("prompts/list")[-1].headers["x-agent-foundry-call-id"] == "call-b"
    finally:
        reset_request_context(token)
        await toolbox.close()


async def test_principal_bound_functions_preserve_secure_proxy_discovery_hook() -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]
    async with (
        toolbox_connection(server, connect=False) as toolbox,
        SecureMCPToolProxy(toolbox) as proxy,
    ):
        await proxy.functions[0].invoke()
        await toolbox.load_tools()
        assert len(server.calls) == 1
        assert toolbox._function_load_callback is not None


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("policy", ["always", {"never": {"read_only": True}}])
async def test_metadata_approval_pauses_and_resumes_once(stream: bool, approved: bool, policy: Any) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool(policy, read_only=True)]
    client = ToolboxApprovalClient("guarded_learn___microsoft_docs_search")
    async with toolbox_connection(server, tool_name_prefix="guarded") as toolbox:
        agent = Agent(client=client, tools=toolbox)
        session = agent.create_session()
        if stream:
            paused_stream = agent.run("Search the docs", session=session, stream=True)
            paused_updates = [update async for update in paused_stream]
            paused = await paused_stream.get_final_response()
            assert any(
                content.type == "function_approval_request" for update in paused_updates for content in update.contents
            )
        else:
            paused = await agent.run("Search the docs", session=session)
        approvals = [
            content
            for message in paused.messages
            for content in message.contents
            if content.type == "function_approval_request"
        ]
        assert len(approvals) == 1
        assert not any(content.type == "function_result" for message in paused.messages for content in message.contents)
        assert server.calls == []
        assert len(client.calls) == 1
        decision = Message("user", [approvals[0].to_function_approval_response(approved=approved)])
        if stream:
            resumed_stream = agent.run(decision, session=session, stream=True)
            resumed_updates = [update async for update in resumed_stream]
            resumed = await resumed_stream.get_final_response()
            assert any(content.type == "function_result" for update in resumed_updates for content in update.contents)
        else:
            resumed = await agent.run(decision, session=session)
        assert resumed.text == "done"
        assert len(server.calls) == int(approved)
        returned = [content for message in resumed.messages for content in message.contents]
        assert sum(content.type == "function_result" for content in returned) == 1
        model_history = [content for message in client.calls[-1] for content in message.contents]
        assert sum(content.type == "function_call" for content in model_history) == 1
        assert sum(content.type == "function_result" for content in model_history) == 1
        assert not any(content.type.startswith("function_approval") for content in model_history)
        await agent.run("Continue", session=session)
        assert len(server.calls) == int(approved)


@pytest.mark.parametrize("stream", [False, True])
async def test_responses_host_returns_metadata_approval_before_tool_execution(stream: bool) -> None:
    mcp_server = ToolboxApprovalServer()
    mcp_server.tools = [toolbox_tool()]
    model = ToolboxApprovalClient("learn___microsoft_docs_search")
    async with toolbox_connection(mcp_server) as toolbox:
        host = ResponsesHostServer(agent=Agent(client=model, tools=toolbox))
        async with host_httpx.AsyncClient(
            transport=host_httpx.ASGITransport(app=host), base_url="http://test"
        ) as client:
            first = await client.post(
                "/responses", json={"model": "test-model", "input": "Search the docs", "stream": stream}
            )
            assert first.status_code == 200
            if stream:
                first_events = [
                    json.loads(line[6:])
                    for line in first.text.splitlines()
                    if line.startswith("data: ") and line != "data: [DONE]"
                ]
                first_body = next(event["response"] for event in first_events if event["type"] == "response.completed")
            else:
                first_body = first.json()
            approvals = [item for item in first_body["output"] if item["type"] == "mcp_approval_request"]
            assert len(approvals) == 1
            assert not any(item["type"] == "function_call_output" for item in first_body["output"])
            assert mcp_server.calls == []
            second = await client.post(
                "/responses",
                json={
                    "model": "test-model",
                    "input": [
                        {"type": "mcp_approval_response", "approval_request_id": approvals[0]["id"], "approve": True}
                    ],
                    "previous_response_id": first_body["id"],
                    "stream": stream,
                },
            )
            assert second.status_code == 200
            if stream:
                second_events = [
                    json.loads(line[6:])
                    for line in second.text.splitlines()
                    if line.startswith("data: ") and line != "data: [DONE]"
                ]
                second_body = next(
                    event["response"] for event in second_events if event["type"] == "response.completed"
                )
            else:
                second_body = second.json()
            assert sum(item["type"] == "function_call_output" for item in second_body["output"]) == 1
            assert len(mcp_server.calls) == 1


async def test_callable_approval_policy_is_composable_without_a_subclass() -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool()]
    server.prompts = [{"name": "summarize", "description": "Summarize the result"}]
    policy = Mock(return_value="always_require")
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(server.handle)) as transport,
        MCPStreamableHTTPTool(
            name="ordinary",
            url="https://toolbox.services.ai.azure.com/mcp",
            http_client=transport,
            tool_name_prefix="local",
            approval_mode=policy,
        ) as toolbox,
    ):
        assert {function.approval_mode for function in toolbox.functions} == {"always_require"}
        items = [call.args[0] for call in policy.call_args_list]
        assert len(items) == 2
        assert any(isinstance(item, Tool) and item.name == "learn___microsoft_docs_search" for item in items)
        assert any(isinstance(item, Prompt) and item.name == "summarize" for item in items)
        functions = list(toolbox.functions)
        policy.return_value = "never_require"
        await toolbox.load_tools()
        await toolbox.load_prompts()
        assert toolbox.functions == functions
        assert all(current is previous for current, previous in zip(toolbox.functions, functions, strict=True))
        assert {function.approval_mode for function in toolbox.functions} == {"never_require"}
        assert policy.call_count == 4


@pytest.mark.parametrize("kind", ["tool", "prompt"])
async def test_callable_approval_requires_an_explicit_initial_decision(kind: str) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool()]
    server.prompts = [{"name": "summarize"}]
    with pytest.raises(ToolExecutionException, match="'always_require' or 'never_require'"):
        async with toolbox_connection(
            server,
            approval_mode=Mock(return_value=None),
            load_tools=kind == "tool",
            load_prompts=kind == "prompt",
        ):
            pytest.fail("A callback without an explicit decision must fail discovery.")


@pytest.mark.parametrize("kind", ["tool", "prompt"])
@pytest.mark.parametrize("invalid", [None, "always", "", True, False, 1, [], {}])
async def test_callable_approval_rejects_invalid_results_atomically(kind: str, invalid: Any) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool(), toolbox_tool(name="learn___second")]
    server.prompts = [{"name": "summarize"}, {"name": "translate"}]
    policy = Mock(return_value="always_require")
    async with toolbox_connection(server, approval_mode=policy, load_prompts=True) as toolbox:
        functions = list(toolbox.functions)
        policy.side_effect = ["never_require", invalid]
        with pytest.raises(ToolExecutionException, match="approval_mode callable"):
            await (toolbox.load_tools() if kind == "tool" else toolbox.load_prompts())
        assert all(current is previous for current, previous in zip(toolbox.functions, functions, strict=True))
        assert {function.approval_mode for function in toolbox.functions} == {"always_require"}


@pytest.mark.parametrize("kind", ["tool", "prompt"])
async def test_callable_approval_errors_preserve_previous_snapshot(kind: str) -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool(), toolbox_tool(name="learn___second")]
    server.prompts = [{"name": "summarize"}, {"name": "translate"}]
    policy = Mock(return_value="never_require")
    async with toolbox_connection(server, approval_mode=policy, load_prompts=True) as toolbox:
        functions = list(toolbox.functions)
        policy.side_effect = ["always_require", ValueError("policy failed")]
        with pytest.raises(ValueError, match="policy failed"):
            await (toolbox.load_tools() if kind == "tool" else toolbox.load_prompts())
        assert toolbox.functions == functions
        assert {function.approval_mode for function in toolbox.functions} == {"never_require"}


async def test_caller_can_wrap_the_foundry_metadata_policy() -> None:
    server = ToolboxApprovalServer()
    server.tools = [toolbox_tool("never")]
    server.prompts = [{"name": "summarize"}]
    async with toolbox_connection(server, load_prompts=True) as toolbox:
        assert {function.approval_mode for function in toolbox.functions} == {"never_require"}
        metadata_policy = toolbox.approval_mode
        assert callable(metadata_policy)
        caller_policy = Mock(side_effect=metadata_policy)
        toolbox.approval_mode = caller_policy
        await toolbox.load_tools()
        assert toolbox.functions[0].approval_mode == "never_require"
        caller_policy.side_effect = None
        caller_policy.return_value = "always_require"
        await toolbox.load_tools()
        assert toolbox.functions[0].approval_mode == "always_require"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("history_source", ["host_managed", "inference_service"])
@pytest.mark.parametrize("continuation", ["response", "conversation"])
async def test_toolbox_oauth_consent_pairs_results_and_continues(
    stream: bool,
    history_source: Literal["host_managed", "inference_service"],
    continuation: str,
) -> None:
    mcp = ToolboxConsentServer()
    model = ConsentModelServer()
    sessions = ConsentSessionStoreProvider()
    async with toolbox_connection(mcp) as toolbox, consent_model_client(model) as chat_client:
        host = ResponsesHostServer(
            Agent(client=chat_client, tools=toolbox),
            history_source=history_source,
            response_store=InMemoryResponseProvider(),
            agent_session_store_provider=sessions,
        )
        payload: dict[str, Any] = {"input": "Run the tools", "stream": stream, "store": True}
        if continuation == "conversation":
            payload["conversation"] = "oauth-conversation"
        first, events = await post_consent_response(host, payload)

        assert first["status"] == "incomplete", first
        assert [item["consent_link"] for item in first["output"] if item["type"] == "oauth_consent_request"] == [
            CONSENT_LINK
        ]
        calls = [item for item in first["output"] if item["type"] == "function_call"]
        results = [item for item in first["output"] if item["type"] == "function_call_output"]
        assert len(calls) == len(results) == 3, first
        assert [item["call_id"] for item in results] == [item["call_id"] for item in calls]
        assert results[0]["output"] == "search-result"
        assert "OAuth consent is required" in results[1]["output"]
        assert results[2]["output"] == "search-result"
        assert [call["name"] for call in mcp.calls] == ["learn___completed", "learn___protected", "learn___later"]
        assert "hidden settlement reply" not in json.dumps(first["output"])
        if stream:
            assert (
                sum(
                    event["type"] == "response.output_item.done" and event["item"]["type"] == "oauth_consent_request"
                    for event in events
                )
                == 1
            )
        saved = await sessions.store.get(first["id"])
        assert saved is not None
        if history_source == "inference_service":
            assert len(model.requests) == 2
            assert model.requests[1]["tool_choice"] == "none"
            assert [item["type"] for item in model.requests[1]["input"]] == ["function_call_output"] * 3
            assert model.requests[1]["input"][0]["output"] == "search-result"
            assert model.requests[1]["input"][2]["output"] == "search-result"
            assert saved.service_session_id == "resp_model_2"
            assert first["usage"]["input_tokens"] == 10
            assert first["usage"]["output_tokens"] == 4
        else:
            assert len(model.requests) == 1
            assert saved.service_session_id is None

        mcp.authorized = True
        payload["input"] = "I have signed in. Continue."
        if continuation == "response":
            payload["previous_response_id"] = first["id"]
        second, _ = await post_consent_response(host, payload)
        assert second["status"] == "completed", second
        assert not any(item["type"] == "oauth_consent_request" for item in second["output"])
        assert [call["name"] for call in mcp.calls] == [
            "learn___completed",
            "learn___protected",
            "learn___later",
            "learn___protected",
        ]
        assert not model.history_errors


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("history_source", ["host_managed", "inference_service"])
@pytest.mark.parametrize("pending_kind", ["input", "approval"])
@pytest.mark.parametrize("approval_resume", [False, True], ids=["ordinary", "approved-replay"])
async def test_toolbox_oauth_consent_preserves_a_mixed_pending_batch(
    stream: bool,
    history_source: Literal["host_managed", "inference_service"],
    pending_kind: Literal["input", "approval"],
    approval_resume: bool,
    passthrough_parse_input: Callable[[ResponsesRequest], Awaitable[ParsedHostedAgentRequest[Any]]],
) -> None:
    mcp = ToolboxConsentServer()
    mcp.tools = [
        toolbox_tool("always" if approval_resume else "never", name=name)
        for name in ("learn___completed", "learn___protected")
    ]
    pending = ConsentPendingInput(pending_kind, require_approval=approval_resume)
    names = ("learn___completed", "learn___protected", pending.function.name)
    if pending_kind == "approval":
        names = (pending.function.name, "learn___completed", "learn___protected")
    model = ConsentModelServer(names)
    sessions = ConsentSessionStoreProvider()
    async with toolbox_connection(mcp) as toolbox, consent_model_client(model, concurrent=True) as chat_client:
        host = ResponsesHostServer(
            Agent(client=chat_client, tools=[toolbox, pending.function], middleware=[pending]),
            history_source=history_source,
            response_store=InMemoryResponseProvider(),
            agent_session_store_provider=sessions,
            # The caller supplies the requested input as a tool result, which default input rejects.
            parse_input=passthrough_parse_input if pending_kind == "input" else None,
        )
        first, _ = await post_consent_response(host, {"input": "Run the tools", "stream": stream})
        if approval_resume:
            approvals = [item for item in first["output"] if item["type"] == "mcp_approval_request"]
            assert len(approvals) == 3
            assert not mcp.calls and not pending.executions
            first, _ = await post_consent_response(
                host,
                {
                    "input": [
                        {"type": "mcp_approval_response", "approval_request_id": approval["id"], "approve": True}
                        for approval in approvals
                    ],
                    "previous_response_id": first["id"],
                    "stream": stream,
                },
            )
        assert first["status"] == "incomplete", first
        assert [item["consent_link"] for item in first["output"] if item["type"] == "oauth_consent_request"] == [
            CONSENT_LINK
        ]
        results = [item for item in first["output"] if item["type"] == "function_call_output"]
        expected_call_ids = [f"call_initial_{position}" for position in range(3)]
        pending_call_id = expected_call_ids[names.index(pending.function.name)]
        assert [item["call_id"] for item in results] == [
            call_id for call_id in expected_call_ids if call_id != pending_call_id
        ]
        assert results[0]["output"] == "search-result"
        assert "OAuth consent is required" in results[1]["output"]
        assert [call["name"] for call in mcp.calls] == ["learn___completed", "learn___protected"]
        assert len(model.requests) == 1
        assert pending.executions == (1 if pending_kind == "input" else 0)
        if pending_kind == "approval":
            approval = next(item for item in first["output"] if item["type"] == "mcp_approval_request")
            decision = {"type": "mcp_approval_response", "approval_request_id": approval["id"], "approve": True}
        else:
            assert "Please supply the missing input." in json.dumps(first["output"])
            decision = {"type": "function_call_output", "call_id": pending_call_id, "output": "provided-input"}

        saved = await sessions.store.get(first["id"])
        assert saved is not None
        await sessions.store.set(first["id"], AgentSession.from_dict(saved.to_dict()))
        second, _ = await post_consent_response(
            host, {"input": [decision], "previous_response_id": first["id"], "stream": stream}
        )
        assert second["status"] == "completed", second
        assert len(model.requests) == 2
        outputs = [item for item in model.requests[1]["input"] if item["type"] == "function_call_output"]
        if history_source == "inference_service":
            assert [item["call_id"] for item in outputs] == expected_call_ids
        else:
            assert len(outputs) == 3
        assert {item["call_id"]: item["output"] for item in outputs} == {
            **{item["call_id"]: item["output"] for item in results},
            pending_call_id: "pending-result" if pending_kind == "approval" else "provided-input",
        }
        assert not model.history_errors
        assert pending.executions == 1
        assert not any(item["type"] == "oauth_consent_request" for item in second["output"])

        third, _ = await post_consent_response(
            host, {"input": "Continue.", "previous_response_id": second["id"], "stream": stream}
        )
        assert third["status"] == "completed", third
        assert len(model.requests) == 3
        if history_source == "inference_service":
            assert not any(item["type"] == "function_call_output" for item in model.requests[2]["input"])
        assert [call["name"] for call in mcp.calls] == ["learn___completed", "learn___protected"]
        assert pending.executions == 1
        assert not model.history_errors


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("history_source", ["host_managed", "inference_service"])
async def test_toolbox_oauth_consent_rejects_unstored_requests(
    stream: bool, history_source: Literal["host_managed", "inference_service"]
) -> None:
    mcp = ToolboxConsentServer()
    model = ConsentModelServer()
    sessions = ConsentSessionStoreProvider()
    provider = InMemoryResponseProvider()
    async with toolbox_connection(mcp) as toolbox, consent_model_client(model) as chat_client:
        host = ResponsesHostServer(
            Agent(client=chat_client, tools=toolbox),
            history_source=history_source,
            response_store=provider,
            agent_session_store_provider=sessions,
        )
        response, _ = await post_consent_response(host, {"input": "Run the tools", "stream": stream, "store": False})
        assert response["status"] == "failed", response
        assert response["error"]["code"] == "invalid_prompt", response
        assert "requires store=true" in response["error"]["message"]
        assert not any(item["type"] == "oauth_consent_request" for item in response["output"])
        assert await sessions.store.get(response["id"]) is None
        assert not model.chains
        async with host_httpx.AsyncClient(
            transport=host_httpx.ASGITransport(app=host), base_url="http://test"
        ) as client:
            stored = await client.get(f"/responses/{response['id']}")
            assert stored.status_code == 404


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("unexpected_call", [False, True], ids=["refused", "unexpected-call"])
async def test_toolbox_oauth_consent_reconciliation_failure_is_not_an_incomplete_response(
    stream: bool, unexpected_call: bool
) -> None:
    mcp = ToolboxConsentServer()
    model = ConsentModelServer()
    model.fail_settlement = not unexpected_call
    model.unexpected_settlement_call = unexpected_call
    sessions = ConsentSessionStoreProvider()
    async with toolbox_connection(mcp) as toolbox, consent_model_client(model) as chat_client:
        host = ResponsesHostServer(
            Agent(client=chat_client, tools=toolbox),
            history_source="inference_service",
            response_store=InMemoryResponseProvider(),
            agent_session_store_provider=sessions,
        )
        response, events = await post_consent_response(host, {"input": "Run the tools", "stream": stream})
        assert response["status"] == "failed", response
        assert not any(item["type"] == "oauth_consent_request" for item in response["output"])
        assert not any(event.get("item", {}).get("type") == "oauth_consent_request" for event in events)
        assert len(model.requests) == 2
        assert [call["name"] for call in mcp.calls] == ["learn___completed", "learn___protected", "learn___later"]
        if unexpected_call:
            saved = await sessions.store.get(response["id"])
            assert saved is not None
            assert saved.service_session_id == "resp_model_2"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("history_source", ["host_managed", "inference_service"])
async def test_toolbox_oauth_consent_allows_an_internally_queued_mcp_dispatch(
    stream: bool, history_source: Literal["host_managed", "inference_service"]
) -> None:
    mcp = ToolboxConsentServer()
    model = ConsentModelServer(("learn___protected", "learn___later"))
    headers = ConsentCallerHeaders()
    mcp.before_consent = headers.later_queued.wait
    async with (
        toolbox_connection(mcp, header_provider=headers.headers) as toolbox,
        consent_model_client(model, concurrent=True) as chat_client,
    ):
        host = ResponsesHostServer(
            Agent(client=chat_client, tools=toolbox, middleware=[headers]),
            response_store=InMemoryResponseProvider(),
            history_source=history_source,
        )
        response, _ = await post_consent_response(host, {"input": "Run the tools", "stream": stream})
        assert response["status"] == "incomplete", response
        assert headers.later_queued.is_set()
        assert [call["name"] for call in mcp.calls] == ["learn___protected", "learn___later"]
        results = [item for item in response["output"] if item["type"] == "function_call_output"]
        assert len(results) == 2
        assert results[1]["output"] == "search-result"


@pytest.mark.parametrize(
    "error",
    [
        {"code": -32000, "message": "ordinary tool failure"},
        {"code": -32006, "message": "https://test.consent.azure-apihub.net/unstructured"},
        {"code": -32006, "message": '{"errors": {}}'},
        {"code": -32006, "message": '{"errors": [null, 1, {"type": "mcp", "error": null}]}'},
        {"code": -32006, "message": '{"errors": [{"type": "mcp", "error": {"code": "OTHER"}}]}'},
        {
            "code": -32006,
            "message": json.dumps({
                "errors": [{"type": "mcp", "error": {"code": "CONSENT_REQUIRED", "message": "javascript:x"}}]
            }),
        },
    ],
)
async def test_toolbox_oauth_consent_does_not_classify_unvalidated_errors(error: dict[str, Any]) -> None:
    mcp = ToolboxConsentServer()
    mcp.error = error
    model = ConsentModelServer()
    async with toolbox_connection(mcp) as toolbox, consent_model_client(model) as chat_client:
        host = ResponsesHostServer(Agent(client=chat_client, tools=toolbox), response_store=InMemoryResponseProvider())
        response, _ = await post_consent_response(host, {"input": "Run the tools"})
        assert response["status"] == "completed", response
        assert not any(item["type"] == "oauth_consent_request" for item in response["output"])
        assert len(mcp.calls) == 3


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("history_source", ["host_managed", "inference_service"])
async def test_toolbox_mixed_consent_errors_remain_function_failures(
    stream: bool, history_source: Literal["host_managed", "inference_service"]
) -> None:
    mcp = ToolboxConsentServer()
    mcp.error["message"] = "tools/call failed " + json.dumps({
        "errors": [
            {"name": "learn", "type": "mcp", "error": {"code": "CONSENT_REQUIRED", "message": CONSENT_LINK}},
            {"name": "calendar", "type": "mcp", "error": {"code": "INTERNAL_ERROR", "message": "Upstream failure"}},
        ]
    })
    model = ConsentModelServer()
    async with toolbox_connection(mcp) as toolbox, consent_model_client(model) as chat_client:
        host = ResponsesHostServer(
            Agent(client=chat_client, tools=toolbox),
            history_source=history_source,
            response_store=InMemoryResponseProvider(),
        )
        response, events = await post_consent_response(host, {"input": "Run the tools", "stream": stream})

        assert response["status"] == "completed", response
        assert not any(item["type"] == "oauth_consent_request" for item in response["output"])
        assert not any(event.get("item", {}).get("type") == "oauth_consent_request" for event in events)
        results = [item for item in response["output"] if item["type"] == "function_call_output"]
        assert len(results) == 3
        assert results[0]["output"] == results[2]["output"] == "search-result"
        assert results[1]["output"].startswith("Error:")
        assert "OAuth consent is required" not in results[1]["output"]
        assert CONSENT_LINK not in json.dumps(response["output"])
        assert [call["name"] for call in mcp.calls] == ["learn___completed", "learn___protected", "learn___later"]
        assert len(model.requests) == 2
        assert model.requests[1].get("tool_choice") != "none"
        assert not model.history_errors


async def test_toolbox_oauth_consent_origin_allowlist_is_enforced() -> None:
    mcp = ToolboxConsentServer()
    model = ConsentModelServer()
    async with toolbox_connection(mcp) as toolbox, consent_model_client(model) as chat_client:
        host = ResponsesHostServer(
            Agent(client=chat_client, tools=toolbox),
            response_store=InMemoryResponseProvider(),
            allowed_oauth_consent_origins=["https://other.example.com"],
        )
        response, _ = await post_consent_response(host, {"input": "Run the tools"})
        assert response["status"] == "failed", response
        assert not any(item["type"] == "oauth_consent_request" for item in response["output"])


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("history_source", ["host_managed", "inference_service"])
async def test_toolbox_oauth_consent_remains_distinct_from_native_policy_approval(
    stream: bool, history_source: Literal["host_managed", "inference_service"]
) -> None:
    mcp = ToolboxConsentServer()
    mcp.tools = [
        toolbox_tool("always", name=name) for name in ("learn___completed", "learn___protected", "learn___later")
    ]
    model = ConsentModelServer()
    sessions = ConsentSessionStoreProvider()
    async with toolbox_connection(mcp) as toolbox, consent_model_client(model) as chat_client:
        host = ResponsesHostServer(
            Agent(client=chat_client, tools=toolbox),
            history_source=history_source,
            response_store=InMemoryResponseProvider(),
            agent_session_store_provider=sessions,
        )
        first, _ = await post_consent_response(host, {"input": "Run the tools", "stream": stream})
        approvals = [item for item in first["output"] if item["type"] == "mcp_approval_request"]
        assert len(approvals) == 3
        assert not mcp.calls
        assert not any(item["type"] == "oauth_consent_request" for item in first["output"])
        decisions = [
            {"type": "mcp_approval_response", "approval_request_id": approval["id"], "approve": True}
            for approval in approvals
        ]
        session = await sessions.store.get(first["id"])
        assert session is not None
        before = session.to_dict()
        async with host_httpx.AsyncClient(
            transport=host_httpx.ASGITransport(app=host), base_url="http://test"
        ) as client:
            rejected = await client.post(
                "/responses",
                json={
                    "model": "test-model",
                    "input": [
                        {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "Keep this instruction."}],
                        },
                        *decisions,
                    ],
                    "previous_response_id": first["id"],
                    "stream": stream,
                },
            )
        assert rejected.status_code == 200, rejected.text
        if stream:
            data_lines = [line[6:] for line in rejected.text.splitlines() if line.startswith("data: ")]
            failed = json.loads(data_lines[-1])["response"]
        else:
            failed = rejected.json()
        assert failed["status"] == "failed", failed
        assert failed["error"]["code"] == "invalid_prompt", failed
        assert "cannot be mixed with new input" in failed["error"]["message"]
        unchanged = await sessions.store.get(first["id"])
        assert unchanged is not None and unchanged.to_dict() == before
        assert not mcp.calls
        second, _ = await post_consent_response(
            host,
            {
                "input": decisions,
                "previous_response_id": first["id"],
                "stream": stream,
            },
        )
        assert second["status"] == "incomplete", second
        assert [item["consent_link"] for item in second["output"] if item["type"] == "oauth_consent_request"] == [
            CONSENT_LINK
        ]
        results = [item for item in second["output"] if item["type"] == "function_call_output"]
        assert len(results) == 3
        assert results[0]["output"] == "search-result"
        assert results[2]["output"] == "search-result"
        assert [call["name"] for call in mcp.calls] == ["learn___completed", "learn___protected", "learn___later"]
        assert not model.history_errors
        saved = await sessions.store.get(second["id"])
        assert saved is not None
        if history_source == "inference_service":
            assert saved.service_session_id == "resp_model_2"
            assert len(model.requests) == 2
            provider_input = model.requests[1]["input"]
            assert sum(item["type"] == "function_call_output" for item in provider_input) == 3
            assert not any(item["type"] in ("function_call", "mcp_approval_response") for item in provider_input)


async def test_generic_mcp_does_not_translate_toolbox_consent() -> None:
    mcp = ToolboxConsentServer()
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(mcp.handle)) as http_client,
        MCPStreamableHTTPTool(
            name="generic", url="https://toolbox.services.ai.azure.com/mcp", http_client=http_client
        ) as generic,
    ):
        with pytest.raises(ToolExecutionException):
            await generic.call_tool("learn___protected")


async def test_toolbox_oauth_consent_background_run_reconciles_in_foreground() -> None:
    mcp = ToolboxConsentServer()
    model = ConsentModelServer()
    async with toolbox_connection(mcp) as toolbox, consent_model_client(model) as chat_client:
        host = ResponsesHostServer(
            Agent(client=chat_client, tools=toolbox),
            history_source="inference_service",
            background_source="inference_service",
            response_store=InMemoryResponseProvider(),
        )
        response, _ = await post_consent_response(host, {"input": "Run the tools", "background": True})
        assert response["status"] == "incomplete", response
        assert any(item["type"] == "oauth_consent_request" for item in response["output"])
        assert len(model.requests) == 2
        assert model.requests[0]["background"] is True
        assert model.requests[1]["background"] is False
        assert model.requests[1]["tool_choice"] == "none"
        assert [item["type"] for item in model.requests[1]["input"]] == ["function_call_output"] * 3


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("history_source", ["host_managed", "inference_service"])
async def test_toolbox_oauth_consent_collects_requests_and_preserves_sibling_results(
    stream: bool, history_source: Literal["host_managed", "inference_service"]
) -> None:
    mcp = ToolboxConsentServer()
    second_link = "https://calendar.consent.azure-apihub.net/authorize"
    mcp.error["message"] = "tools/call failed " + json.dumps({
        "errors": [
            {"name": "learn", "type": "mcp", "error": {"code": "CONSENT_REQUIRED", "message": CONSENT_LINK}},
            {"name": "calendar", "type": "mcp", "error": {"code": "CONSENT_REQUIRED", "message": second_link}},
        ]
    })
    model = ConsentModelServer()
    async with toolbox_connection(mcp) as toolbox, consent_model_client(model) as chat_client:
        host = ResponsesHostServer(
            Agent(client=chat_client, tools=toolbox),
            history_source=history_source,
            response_store=InMemoryResponseProvider(),
        )
        response, _ = await post_consent_response(host, {"input": "Run the tools", "stream": stream})
        assert response["status"] == "incomplete", response
        assert [item["consent_link"] for item in response["output"] if item["type"] == "oauth_consent_request"] == [
            CONSENT_LINK,
            second_link,
        ]
        results = [item for item in response["output"] if item["type"] == "function_call_output"]
        assert len(results) == 3
        assert results[0]["output"] == results[2]["output"] == "search-result"
        assert "OAuth consent is required" in results[1]["output"]
        assert [call["name"] for call in mcp.calls] == ["learn___completed", "learn___protected", "learn___later"]
