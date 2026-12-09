# Copyright (c) Microsoft. All rights reserved.

"""Helpers for the MCP Skills extension discovery tests."""

import hashlib
from collections.abc import Callable, Mapping
from typing import Any

from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.skills import Skills as ServerSkills
from mcp.shared.skills import GetSkillResult, ListSkillsResult
from mcp.shared.skills import Skill as MCPListedSkill
from mcp.shared.skills import SkillResource as MCPListedSkillResource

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
    """Create an MCP Skills source through ``SecureMCPToolProxy``.

    An SDK ``Client`` is assigned as the tool's ``mcp_client``; anything else is assigned as a caller-owned ``session``.
    """
    mcp_tool = (
        MCPTool(name="skills", mcp_client=client)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        if isinstance(client, Client)
        else MCPTool(name="skills", session=client)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
    )
    proxy = (
        SecureMCPToolProxy(mcp_tool)
        if server_ifc_policy is None
        else SecureMCPToolProxy(mcp_tool, server_ifc_policy=server_ifc_policy)
    )
    source = proxy.skills_source(options)
    assert isinstance(source, MCPSkillsSource)
    return source
