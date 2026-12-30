# Copyright (c) Microsoft. All rights reserved.

"""Helpers for the MCP Skills extension discovery tests."""

import hashlib
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from mcp import Client
from mcp.extensions.skills.server import Skills as ServerSkills
from mcp.extensions.skills.types import GetSkillResult, ListSkillsResult
from mcp.extensions.skills.types import Skill as MCPListedSkill
from mcp.extensions.skills.types import SkillResource as MCPListedSkillResource
from mcp.server.mcpserver import MCPServer

from agent_framework import MCPSkillsSource, MCPSkillsSourceOptions
from agent_framework._mcp import MCPTool
from agent_framework.security import SecureMCPToolProxy

CHECKLIST_TEXT = "Checklist"


def make_skill_md(name: str = "unit-converter") -> str:
    """Build the SKILL.md content that matches ``make_listed_skill(name)``."""
    return f"---\nname: {name}\ndescription: The {name} skill.\n---\n# {name}\n"


def _listed_resource(uri: str, content: str) -> MCPListedSkillResource:
    data = content.encode()
    return MCPListedSkillResource(uri=uri, digest="sha256:" + hashlib.sha256(data).hexdigest(), size=len(data))


def make_listed_skill(
    name: str = "unit-converter",
    *,
    dynamic: bool = False,
    checklist: str = CHECKLIST_TEXT,
) -> MCPListedSkill:
    """Build a listed skill with a static SKILL.md and checklist manifest, or a dynamic one.

    Static manifests carry the real size and SHA-256 of ``make_skill_md(name)`` and ``checklist``.
    """
    skill_md_uri = f"skill://{name}/SKILL.md"
    resources: Any = "dynamic"
    if not dynamic:
        resources = [
            _listed_resource(skill_md_uri, make_skill_md(name)),
            _listed_resource(f"skill://{name}/references/checklist.md", checklist),
        ]
    return MCPListedSkill(
        uri=skill_md_uri,
        frontmatter={"name": name, "description": f"The {name} skill."},
        resources=resources,
    )


def make_skills_server(
    resources: Mapping[str, str],
    *,
    advertise: bool = True,
    dynamic_skills: bool = False,
    list_skills: Callable[..., Any] | None = None,
    read_directory: Callable[..., Any] | None = None,
) -> tuple[MCPServer, list[str]]:
    """Build an in-memory MCP server exposing ``resources`` and optionally the Skills extension.

    Returns the server and a list that records every resource URI read from it.
    """
    reads: list[str] = []
    listed = make_listed_skill(dynamic=dynamic_skills)

    async def default_list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
        return ListSkillsResult(skills=[listed])

    async def get_skill(_ctx: Any, _params: Any) -> GetSkillResult:
        return GetSkillResult(skill=listed)

    extensions = (
        [
            ServerSkills(
                list_skills=list_skills or default_list_skills,
                get_skill=get_skill,
                read_directory=read_directory,
            )
        ]
        if advertise
        else []
    )
    server = MCPServer("catalog", extensions=extensions)

    def register(uri: str, text: str) -> None:
        @server.resource(uri)
        def _read() -> str:
            reads.append(uri)
            return text

    for uri, text in resources.items():
        register(uri, text)
    return server, reads


def make_secure_skills_source(
    client: Any,
    *,
    server_ifc_policy: Any | None = None,
    options: MCPSkillsSourceOptions | None = None,
) -> MCPSkillsSource:
    """Create an MCP Skills source through ``SecureMCPToolProxy`` over a caller-owned ``mcp_client``."""
    mcp_tool = MCPTool(name="skills", mcp_client=client)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    proxy = (
        SecureMCPToolProxy(mcp_tool)
        if server_ifc_policy is None
        else SecureMCPToolProxy(mcp_tool, server_ifc_policy=server_ifc_policy)
    )
    source = proxy.skills_source(options)
    assert isinstance(source, MCPSkillsSource)
    return source


def make_listed_client(
    responses: Mapping[str, Any],
    *,
    skills: Sequence[MCPListedSkill] | None = None,
    read_resource: Callable[[str], Any] | None = None,
) -> Any:
    """Build a mock high-level ``mcp.Client`` that registered and negotiated the Skills extension.

    Each `skills/list` request returns `skills` or one dynamic `unit-converter` skill matching
    `make_skill_md()`.
    ``read_resource`` serves ``responses``; unknown URIs raise a resource-not-found error.
    """
    from unittest.mock import AsyncMock, Mock

    from mcp import MCPError
    from mcp.extensions.skills.types import EXTENSION_ID

    listed = list(skills) if skills is not None else [make_listed_skill(dynamic=True)]

    async def default_read_resource(uri: str) -> Any:
        if uri in responses:
            return responses[uri]
        raise MCPError(-32002, f"Resource not found: {uri}")

    reader = read_resource or default_read_resource

    async def read(uri: Any, **_: Any) -> Any:
        return await reader(str(uri))

    client = Mock(spec=Client)
    client.read_resource = AsyncMock(side_effect=read)
    client.server_capabilities.extensions = {EXTENSION_ID: {}}
    client.server_info.name = "catalog"
    client.request = AsyncMock(return_value=ListSkillsResult(skills=listed))
    client.extension = Mock(return_value=Mock())
    return client
