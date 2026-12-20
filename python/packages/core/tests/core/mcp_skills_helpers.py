# Copyright (c) Microsoft. All rights reserved.

"""Helpers for the MCP Skills extension discovery tests."""

from collections.abc import Callable, Mapping
from typing import Any

from mcp.extensions.skills.server import Skills as ServerSkills
from mcp.extensions.skills.types import GetSkillResult, ListSkillsResult
from mcp.extensions.skills.types import Skill as MCPListedSkill
from mcp.extensions.skills.types import SkillResource as MCPListedSkillResource
from mcp.server.mcpserver import MCPServer


def make_listed_skill(name: str = "unit-converter", *, dynamic: bool = False) -> MCPListedSkill:
    """Build a listed skill with a static SKILL.md and checklist manifest, or a dynamic one."""
    skill_md_uri = f"skill://{name}/SKILL.md"
    resources: Any = "dynamic"
    if not dynamic:
        resources = [
            MCPListedSkillResource(uri=skill_md_uri, digest="sha256:" + "0" * 64, size=1),
            MCPListedSkillResource(uri=f"skill://{name}/references/checklist.md", digest="sha256:" + "0" * 64, size=1),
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
    list_skills: Callable[..., Any] | None = None,
) -> tuple[MCPServer, list[str]]:
    """Build an in-memory MCP server exposing ``resources`` and optionally the Skills extension.

    Returns the server and a list that records every resource URI read from it.
    """
    reads: list[str] = []
    listed = make_listed_skill()

    async def default_list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
        return ListSkillsResult(skills=[listed])

    async def get_skill(_ctx: Any, _params: Any) -> GetSkillResult:
        return GetSkillResult(skill=listed)

    extensions = (
        [ServerSkills(list_skills=list_skills or default_list_skills, get_skill=get_skill)] if advertise else []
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
