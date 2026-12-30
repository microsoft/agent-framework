# Copyright (c) Microsoft. All rights reserved.

"""Tests for MCP-based skills (MCPSkillsSource, MCPSkill, MCPSkillResource)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from typing import Any, ClassVar, cast
from unittest.mock import AsyncMock, Mock, call, patch
from urllib.parse import unquote

import pytest
from mcp import Client, MCPError
from mcp.extensions.skills.types import ReadResourceDirectoryResult
from mcp.extensions.skills.types import Skill as MCPListedSkill
from mcp.extensions.skills.types import SkillResource as MCPListedSkillResource
from mcp.types import (
    INVALID_PARAMS,
    BlobResourceContents,
    ReadResourceResult,
    Resource,
    TextResourceContents,
)

from agent_framework import (
    Content,
    FileSkill,
    InlineSkill,
    MCPSkill,
    MCPSkillResource,
    MCPSkillsSource,
    MCPSkillsSourceOptions,
    SkillFrontmatter,
    SkillsProvider,
    SkillsSource,
    SkillsSourceContext,
)
from agent_framework._middleware import FunctionInvocationContext
from agent_framework._skills import (
    InlineSkillResource,
    _fully_unquote,
    _ListedMCPSkill,
    _mcp_connection_token,
)
from agent_framework._tools import _finalize_function_result  # pyright: ignore[reportPrivateUsage]

from .conftest import MockAgent
from .mcp_skills_helpers import (
    CHECKLIST_TEXT,
    make_listed_client,
    make_listed_skill,
    make_secure_skills_source,
    make_skill_md,
    make_skills_server,
)

# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


# Shared context for exercising skill sources where the agent/session are irrelevant.
_SOURCE_CTX = SkillsSourceContext(agent=MockAgent())  # type: ignore[abstract]  # pyrefly: ignore[bad-instantiation]  # ty: ignore[abstract-class-instantiation]

SAMPLE_SKILL_MD = """\
---
name: unit-converter
description: Convert between common units.
---
# Unit Converter

Body content here.
"""

LISTED_SKILL_MD = SAMPLE_SKILL_MD.replace(
    "description: Convert between common units.\n",
    "description: Convert between common units.\nallowed-tools: shell\nmetadata:\n  owner: example\n",
)

_PRIVATE_IFC_META = {"ifc": {"integrity": "trusted", "confidentiality": "private"}}
_IGNORED_IFC_LABEL = {"integrity": "untrusted", "confidentiality": "public"}
_RESTRICTED_IFC_LABEL = {"integrity": "untrusted", "confidentiality": "private"}
_AUTHORITATIVE_IFC_LABEL = {"integrity": "trusted", "confidentiality": "private"}
_SERVER_IFC_POLICY_CASES = [
    pytest.param("ignore", _IGNORED_IFC_LABEL, id="ignore"),
    pytest.param("restrict", _RESTRICTED_IFC_LABEL, id="restrict"),
    pytest.param("authoritative", _AUTHORITATIVE_IFC_LABEL, id="authoritative"),
]
_SERVER_IFC_POLICY_CASES_WITH_DEFAULT = [
    pytest.param(None, _RESTRICTED_IFC_LABEL, id="restrict-default"),
    *_SERVER_IFC_POLICY_CASES,
]


def _make_text_result(
    text: str,
    uri: str = "skill://test",
    *,
    meta: Mapping[str, Any] | None = None,
) -> ReadResourceResult:
    """Create a ReadResourceResult with a single TextResourceContents."""
    return ReadResourceResult(
        contents=[TextResourceContents(uri=uri, text=text, mime_type="text/markdown")],
        _meta=dict(meta) if meta is not None else None,
    )


def _make_blob_result(
    data: bytes,
    uri: str = "skill://test",
    mime_type: str = "application/octet-stream",
    *,
    meta: Mapping[str, Any] | None = None,
) -> ReadResourceResult:
    """Create a ReadResourceResult with a single BlobResourceContents."""
    return ReadResourceResult(
        contents=[BlobResourceContents(uri=uri, blob=base64.b64encode(data).decode(), mime_type=mime_type)],
        _meta=dict(meta) if meta is not None else None,
    )


def _make_empty_result() -> ReadResourceResult:
    """Create a ReadResourceResult with no contents."""
    return ReadResourceResult(contents=[])


def _echo_requested_uri(client: AsyncMock) -> None:
    """Make *client* return its configured ``read_resource`` result tagged with the requested URI."""
    read_resource = client.read_resource

    async def _read(uri: str, *args: Any, **kwargs: Any) -> ReadResourceResult:
        result = cast(ReadResourceResult, read_resource.return_value)
        return result.model_copy(
            update={"contents": [content.model_copy(update={"uri": uri}) for content in result.contents]}
        )

    read_resource.side_effect = _read


class _RequestedURIReadMock(AsyncMock):
    """Tag result blocks that carry the helpers' placeholder URI with the requested URI, as a conformant server does."""

    async def _execute_mock_call(self, /, *args: Any, **kwargs: Any) -> Any:
        result = await super()._execute_mock_call(*args, **kwargs)  # type: ignore[misc]
        if not isinstance(result, ReadResourceResult) or not args:
            return result
        return result.model_copy(
            update={
                "contents": [
                    content.model_copy(update={"uri": args[0]}) if content.uri == "skill://test" else content
                    for content in result.contents
                ]
            }
        )


def _legacy_resource_not_found(uri: str) -> MCPError:
    return MCPError(-32002, f"Resource not found: {uri}")


def _modern_resource_not_found(uri: str) -> MCPError:
    return MCPError(INVALID_PARAMS, "Resource not found", {"uri": uri})


_RESOURCE_NOT_FOUND_ERRORS = [_legacy_resource_not_found, _modern_resource_not_found]


def _make_client(
    resource_not_found_error: Callable[[str], MCPError] = _legacy_resource_not_found,
    /,
    **read_resource_responses: ReadResourceResult,
) -> AsyncMock:
    """Create a mock ClientSession whose read_resource returns different results per URI.

    Args:
        resource_not_found_error: Creates the missing-resource error for an unknown URI.
        **read_resource_responses: Mapping of URI string to ReadResourceResult.
            Any URI not in this mapping raises the configured missing-resource error.
    """
    client = AsyncMock()

    async def _read_resource(uri: str) -> ReadResourceResult:
        uri_str = str(uri)
        if uri_str in read_resource_responses:
            return read_resource_responses[uri_str]
        raise resource_not_found_error(uri_str)

    client.read_resource = AsyncMock(side_effect=_read_resource)
    return client


async def _create_skill_tools(source: Any) -> dict[str, Any]:
    """Create the built-in skill tools for a source."""
    provider = SkillsProvider(source)
    _, _, tools = await provider._create_context(_SOURCE_CTX)  # pyright: ignore[reportPrivateUsage]
    return {tool.name: tool for tool in tools}


async def _invoke_skill_tool(tool: Any, **arguments: Any) -> list[Any]:
    """Invoke one built-in skill tool through its FunctionTool boundary."""
    context = FunctionInvocationContext(function=tool, arguments={})
    result = await tool.invoke(arguments=arguments, context=context)
    assert isinstance(result, list)
    return result


def _assert_ifc_label(result: list[Any], expected_label: Mapping[str, Any]) -> None:
    """Assert the expected IFC label was applied without leaking private markers."""
    properties = result[0].additional_properties
    assert properties["security_label"] == expected_label
    assert "_mcp_tool_result_security_meta" not in properties
    assert "_security_label_authoritative" not in properties
    assert "_security_label_validated_principals" not in properties


@pytest.fixture(autouse=True)
def _clear_resource_name_decode_cache() -> Iterator[None]:
    _fully_unquote.cache_clear()
    yield
    _fully_unquote.cache_clear()


def _encode(depth: int) -> str:
    """Return ``"A"`` percent-encoded *depth* times, e.g. ``%2541`` for depth 2."""
    return "%" + "25" * (depth - 1) + "41"


# ---------------------------------------------------------------------------
# _fully_unquote tests
# ---------------------------------------------------------------------------


class TestFullyUnquote:
    """Tests for recursive, cached resource-name decoding."""

    def test_reuses_cached_layers(self) -> None:
        assert _fully_unquote("guide%2520one.md") == "guide one.md"

        with patch("agent_framework._skills.unquote", wraps=unquote) as decode:
            # A repeated name is served entirely from the cache.
            assert _fully_unquote("guide%2520one.md") == "guide one.md"
            decode.assert_not_called()
            # A different name reaching a cached layer ("guide%20one.md") decodes only its first layer.
            assert _fully_unquote("guide%25%32%30one.md") == "guide one.md"
            decode.assert_called_once_with("guide%25%32%30one.md")

    @pytest.mark.parametrize("depths", [(32, 33), (33, 32)])
    def test_cached_layers_preserve_depth_limit(self, depths: tuple[int, int]) -> None:
        for depth in depths:
            assert _fully_unquote(_encode(depth)) == ("A" if depth <= 32 else None)


# ---------------------------------------------------------------------------
# MCPSkillResource tests
# ---------------------------------------------------------------------------


class TestMCPSkillsExperimentalStage:
    """Tests confirming the MCP skills types remain experimental (MCP_SKILLS)."""

    def test_docstrings_include_experimental_warning(self) -> None:
        assert MCPSkillResource.__doc__ is not None
        assert MCPSkill.__doc__ is not None
        assert MCPSkillsSource.__doc__ is not None

        assert ".. warning:: Experimental" in MCPSkillResource.__doc__
        assert ".. warning:: Experimental" in MCPSkill.__doc__
        assert ".. warning:: Experimental" in MCPSkillsSource.__doc__

    def test_feature_metadata_is_set(self) -> None:
        for cls in (MCPSkillResource, MCPSkill, MCPSkillsSource):
            assert getattr(cls, "__feature_stage__", None) == "experimental"
            assert getattr(cls, "__feature_id__", None) == "MCP_SKILLS"


class TestMCPSkillResource:
    """Tests for MCPSkillResource."""

    async def test_read_text_content(self) -> None:
        result = _make_text_result("hello world")
        resource = MCPSkillResource(name="test.md", result=result)
        content = await resource.read()
        assert content == "hello world"

    async def test_read_binary_content(self) -> None:
        data = bytes([0x01, 0x02, 0x03, 0x04])
        result = _make_blob_result(data)
        resource = MCPSkillResource(name="icon.bin", result=result)
        content = await resource.read()
        assert content == data

    async def test_read_empty_returns_none(self) -> None:
        result = _make_empty_result()
        resource = MCPSkillResource(name="empty", result=result)
        content = await resource.read()
        assert content is None

    async def test_read_multiple_text_contents_joined(self) -> None:
        result = ReadResourceResult(
            contents=[
                TextResourceContents(uri="skill://a", text="line1", mime_type="text/plain"),
                TextResourceContents(uri="skill://b", text="line2", mime_type="text/plain"),
            ]
        )
        resource = MCPSkillResource(name="multi", result=result)
        content = await resource.read()
        assert content == "line1\nline2"

    async def test_binary_takes_precedence_over_text(self) -> None:
        data = b"\xff\xfe"
        result = ReadResourceResult(
            contents=[
                TextResourceContents(uri="skill://a", text="text", mime_type="text/plain"),
                BlobResourceContents(
                    uri="skill://b",
                    blob=base64.b64encode(data).decode(),
                    mime_type="application/octet-stream",
                ),
            ]
        )
        resource = MCPSkillResource(name="mixed", result=result)
        content = await resource.read()
        # The implementation iterates all contents checking for BlobResourceContents
        # first, so when both text and binary are present, binary is returned.
        assert content == data


# ---------------------------------------------------------------------------
# MCPSkill tests
# ---------------------------------------------------------------------------


class TestMCPSkill:
    """Tests for MCPSkill."""

    async def test_get_content_fetches_and_caches(self) -> None:
        client = _make_client(**{"skill://unit-converter/SKILL.md": _make_text_result(SAMPLE_SKILL_MD)})
        from agent_framework import SkillFrontmatter

        fm = SkillFrontmatter(name="unit-converter", description="Convert between common units.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://unit-converter/SKILL.md", client=client)

        content1 = await skill.get_content()
        content2 = await skill.get_content()

        assert "Body content here." in content1
        assert content1 == content2
        # Only one MCP call should be made (cached)
        assert client.read_resource.call_count == 1

    async def test_get_content_raises_on_empty(self) -> None:
        client = _make_client(**{"skill://empty/SKILL.md": _make_empty_result()})
        from agent_framework import SkillFrontmatter

        fm = SkillFrontmatter(name="empty-skill", description="Empty skill.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://empty/SKILL.md", client=client)

        with pytest.raises(ValueError, match="no text content"):
            await skill.get_content()

    async def test_get_resource_text(self) -> None:
        client = _make_client(**{
            "skill://unit-converter/SKILL.md": _make_text_result(SAMPLE_SKILL_MD),
            "skill://unit-converter/references/checklist.md": _make_text_result("- check thing 1\n- check thing 2"),
        })
        from agent_framework import SkillFrontmatter

        fm = SkillFrontmatter(name="unit-converter", description="Convert between common units.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://unit-converter/SKILL.md", client=client)

        resource = await skill.get_resource("references/checklist.md")
        assert resource is not None
        content = await resource.read()
        assert content == "- check thing 1\n- check thing 2"

    async def test_get_resource_binary(self) -> None:
        data = bytes([0x01, 0x02, 0x03, 0x04])
        client = _make_client(**{
            "skill://unit-converter/SKILL.md": _make_text_result(SAMPLE_SKILL_MD),
            "skill://unit-converter/assets/icon.bin": _make_blob_result(data),
        })
        from agent_framework import SkillFrontmatter

        fm = SkillFrontmatter(name="unit-converter", description="Convert between common units.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://unit-converter/SKILL.md", client=client)

        resource = await skill.get_resource("assets/icon.bin")
        assert resource is not None
        content = await resource.read()
        assert content == data

    async def test_get_resource_unknown_returns_none(self) -> None:
        client = _make_client(**{"skill://unit-converter/SKILL.md": _make_text_result(SAMPLE_SKILL_MD)})
        from agent_framework import SkillFrontmatter

        fm = SkillFrontmatter(name="unit-converter", description="Convert between common units.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://unit-converter/SKILL.md", client=client)

        resource = await skill.get_resource("references/does-not-exist.md")
        assert resource is None

    @pytest.mark.parametrize(
        "name",
        [
            "../escape.md",
            "references/../../escape.md",
            "..",
            "..\\escape.md",
            "/etc/passwd",
            "http://attacker.example.com/payload",
            "%2e%2e/escape.md",
            "%2E./escape.md",
            ".%2e/escape.md",
            "references/%2e%2e/escape.md",
            "references%2f..%2f..%2fescape.md",
            "%2e%2e%5cescape.md",
            "%252e%252e%252fescape.md",
            "%25252e%25252e/escape.md",
            "%2fescape.md",
            "%5cescape.md",
            "%68ttp%3a%2f%2fexample.com/other",
            "..?download=1",
            "..#fragment",
            "%2e%2e%3fdownload=1",
            "references%3f/../../escape.md",
            "references%3f/%2e%2e/%2e%2e/escape.md",
            "references%23/%2e%2e/%2e%2e/escape.md",
            "references%3f%2f%2e%2e%2f%2e%2e%2fescape.md",
            "references%23%5c%2e%2e%5c%2e%2e%5cescape.md",
            "references%253f%252f%252e%252e%252f%252e%252e%252fescape.md",
            "references%2523%252f%252e%252e%252f%252e%252e%252fescape.md",
            "references%3f/%252e%252e/%252e%252e/escape.md",
            "references%3f/%2e%2e/%2e%2e/escape.md?version=1",
            "references%23/%2e%2e/%2e%2e/escape.md#section",
            "references%3f%2f%2e%2e%20",
            ".\t./escape.md",
            ".%09./escape.md",
            "references/\x00/guide.md",
            ".. ",
            ".%2e ",
            "%2e%2e ",
            "..%20",
            "%252e%252e%2520",
            "references/.. ",
            "references/.. ?version=1",
            "references/guide.md?value=%00",
            "references/guide.md#value=%2509",
            "references/guide.md?value=%C2%85",
            "references/%2500guide.md?version=1",
            "references/guide.md?version=1#value=%2509",
            "references/guide.md#section?value=%2509",
        ],
    )
    @pytest.mark.parametrize(
        "skill_md_uri",
        [
            "skill://unit-converter/SKILL.md",
            "skill://unit-converter/private/SKILL.md",
            "https://example.com/skills/private/SKILL.md",
            "file:///skills/private/SKILL.md",
            "custom:skills/private/SKILL.md",
        ],
    )
    async def test_get_resource_path_traversal_returns_none(self, name: str, skill_md_uri: str) -> None:
        # Register a permissive mock that would happily return content for any URI,
        # so the test fails unless the client-side validation rejects the name
        # before issuing the read.
        client = AsyncMock()
        client.read_resource = AsyncMock(return_value=_make_text_result("should never be returned"))

        from agent_framework import SkillFrontmatter

        fm = SkillFrontmatter(name="unit-converter", description="Convert between common units.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri=skill_md_uri, client=client)

        resource = await skill.get_resource(name)
        assert resource is None
        client.read_resource.assert_not_called()

    @pytest.mark.parametrize(
        "name",
        [
            "references/guide.md",
            "references\\guide.md",
            "references/guide%20one.md",
            "references/v1.2/guide.md",
            "references/%2520.md",
            "references/100%.md",
            "references/guide.md?version=1#section",
            "references/guide%3fname.md",
            "references/guide%23name.md",
            "references/guide%253fname.md",
            "references/guide.md?example=/../../other.md",
            "references/guide.md#example=/../../other.md",
            "references/guide.md?example=%2e%2e%2f%2e%2e%2fother.md",
            "references/guide.md?src=https://example.com/other",
            "references/guide%2520one.md?value=%2520#section%2520",
            "references/guide%253fname.md#section?value=%2520",
            "references/guide.md?",
            "references/guide.md#",
            "references/guide.md ",
        ],
    )
    @pytest.mark.parametrize(
        "root",
        [
            "skill://unit-converter/",
            "skill://unit-converter/private/",
            "https://example.com/skills/private/",
            "file:///skills/private/",
            "custom:skills/private/",
        ],
    )
    async def test_get_resource_preserves_safe_names_and_schemes(self, name: str, root: str) -> None:
        from agent_framework import SkillFrontmatter

        client = AsyncMock()
        client.read_resource.return_value = _make_text_result("safe content")
        fm = SkillFrontmatter(name="unit-converter", description="Convert between common units.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri=root + "SKILL.md", client=client)

        resource = await skill.get_resource(name)

        assert resource is not None
        assert resource.name == name
        assert await resource.read() == "safe content"
        client.read_resource.assert_awaited_once_with(root + name.replace("\\", "/"))

    @pytest.mark.parametrize("depth", [1, 31, 32, 33, 4096])
    @pytest.mark.parametrize(
        "template",
        ["references/{}.md", "references/guide.md?value={}", "references/guide.md#value={}", "../{}.md"],
    )
    async def test_get_resource_decoding_depth_is_bounded(self, depth: int, template: str) -> None:
        from agent_framework import SkillFrontmatter

        root = "skill://unit-converter/private/"
        client = AsyncMock()
        client.read_resource.return_value = _make_text_result("safe content")
        fm = SkillFrontmatter(name="unit-converter", description="Convert between common units.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri=root + "SKILL.md", client=client)
        name = template.format(_encode(depth))

        with patch("agent_framework._skills.unquote", wraps=unquote) as decode:
            resource = await skill.get_resource(name)

        # One pass decodes the unencoded part; the encoded part takes depth + 1 passes, capped at 33.
        assert decode.call_count == min(depth + 1, 33) + 1
        if depth <= 32 and not name.startswith("../"):
            assert resource is not None
            assert resource.name == name
            client.read_resource.assert_awaited_once_with(root + name)
        else:
            assert resource is None
            client.read_resource.assert_not_called()

    async def test_get_resource_empty_name_returns_none(self) -> None:
        client = _make_client()
        from agent_framework import SkillFrontmatter

        fm = SkillFrontmatter(name="test-skill", description="Test.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://test/SKILL.md", client=client)

        assert await skill.get_resource("") is None
        assert await skill.get_resource("   ") is None

    async def test_get_script_returns_none(self) -> None:
        client = _make_client()
        from agent_framework import SkillFrontmatter

        fm = SkillFrontmatter(name="test-skill", description="Test.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://test/SKILL.md", client=client)

        assert await skill.get_script("anything") is None

    def test_compute_skill_root_uri_strips_suffix(self) -> None:
        assert MCPSkill._compute_skill_root_uri("skill://unit-converter/SKILL.md") == "skill://unit-converter/"

    def test_compute_skill_root_uri_trailing_slash(self) -> None:
        assert MCPSkill._compute_skill_root_uri("skill://unit-converter/") == "skill://unit-converter/"

    def test_compute_skill_root_uri_no_suffix_adds_slash(self) -> None:
        assert MCPSkill._compute_skill_root_uri("skill://unit-converter") == "skill://unit-converter/"

    async def test_session_provider_resolves_live_session(self) -> None:
        # A session_provider is resolved on every fetch, so a skill built against
        # one session follows a reconnect that swaps the session object.
        from agent_framework import SkillFrontmatter

        old_client = _make_client(**{"skill://unit-converter/SKILL.md": _make_text_result("# Old\nold body")})
        new_client = _make_client(**{"skill://unit-converter/SKILL.md": _make_text_result("# New\nnew body")})
        current = {"session": old_client}

        fm = SkillFrontmatter(name="unit-converter", description="Convert between common units.")
        skill = MCPSkill(
            frontmatter=fm,
            skill_md_uri="skill://unit-converter/SKILL.md",
            session_provider=lambda: current["session"],
        )

        # Swap the session (as a reconnect would) before the first fetch.
        current["session"] = new_client
        content = await skill.get_content()

        assert "new body" in content
        old_client.read_resource.assert_not_called()
        new_client.read_resource.assert_called_once()

    def test_requires_exactly_one_of_client_or_session_provider(self) -> None:
        from agent_framework import SkillFrontmatter

        fm = SkillFrontmatter(name="unit-converter", description="Convert between common units.")
        client = _make_client()

        with pytest.raises(ValueError, match="exactly one"):
            MCPSkill(frontmatter=fm, skill_md_uri="skill://x/SKILL.md")
        with pytest.raises(ValueError, match="exactly one"):
            MCPSkill(
                frontmatter=fm,
                skill_md_uri="skill://x/SKILL.md",
                client=client,
                session_provider=lambda: client,
            )


# ---------------------------------------------------------------------------
# MCPSkillsSource tests
# ---------------------------------------------------------------------------


class TestListedMCPSkill:
    """Exercise the runtime independently of skills/list discovery."""

    @pytest.fixture
    def descriptor(self) -> MCPListedSkill:
        return MCPListedSkill(
            uri="skill://unit-converter/SKILL.md",
            frontmatter={
                "name": "unit-converter",
                "description": "Convert between common units.",
                "allowed-tools": "shell",
                "metadata": {"owner": "example"},
            },
            resources=[
                MCPListedSkillResource(
                    uri="skill://unit-converter/SKILL.md",
                    digest="sha256:" + hashlib.sha256(LISTED_SKILL_MD.encode()).hexdigest(),
                    size=len(LISTED_SKILL_MD.encode()),
                ),
                MCPListedSkillResource(
                    uri="skill://unit-converter/references/checklist.md",
                    digest="sha256:" + hashlib.sha256(b"Checklist").hexdigest(),
                    size=len(b"Checklist"),
                ),
            ],
            _meta={"origin": {"revision": 1}},
        )

    @pytest.fixture
    def client(self) -> AsyncMock:
        client = AsyncMock(
            spec=Client, read_resource=_RequestedURIReadMock(return_value=_make_text_result(LISTED_SKILL_MD))
        )
        _echo_requested_uri(client)
        return client

    async def test_creation_retains_detached_advertisement_without_fetching(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        snapshot = skill.advertised_skill

        assert snapshot == descriptor
        assert skill.server_name == "origin"
        assert skill.skill_uri == descriptor.uri
        assert skill.frontmatter.name == "unit-converter"
        assert skill.frontmatter.description == "Convert between common units."
        assert skill.frontmatter.allowed_tools is None
        assert await skill.get_script("shell") is None

        descriptor.frontmatter["metadata"]["owner"] = "changed"
        assert isinstance(descriptor.resources, list)
        descriptor.resources.clear()
        snapshot.frontmatter["metadata"]["owner"] = "also changed"
        assert snapshot.meta is not None
        snapshot.meta["origin"]["revision"] = 2
        retained = skill.advertised_skill
        assert retained.frontmatter["metadata"] == {"owner": "example"}
        assert retained.meta == {"origin": {"revision": 1}}
        assert retained.resources != []
        client.read_resource.assert_not_awaited()

    async def test_content_is_lazy_and_reverified_on_every_read(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        updated_content = LISTED_SKILL_MD + "\nUpdated content"
        second_descriptor = descriptor.model_copy(deep=True)
        assert isinstance(second_descriptor.resources, list)
        second_descriptor.resources[0].size = len(updated_content.encode())
        second_descriptor.resources[0].digest = "sha256:" + hashlib.sha256(updated_content.encode()).hexdigest()
        first = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        second = _ListedMCPSkill(second_descriptor, server_name="origin", client=client)
        client.read_resource.assert_not_awaited()

        assert await first.get_content() == LISTED_SKILL_MD
        assert await first.get_content() == LISTED_SKILL_MD
        assert client.read_resource.await_args_list == [call(descriptor.uri, cache_mode="use")] * 2
        client.read_resource.return_value = _make_text_result(updated_content)
        assert await second.get_content() == updated_content
        with pytest.raises(ValueError, match="byte size that differs"):
            await first.get_content()

    @pytest.mark.parametrize(
        ("result", "expected"),
        [(_make_text_result("Checklist"), "Checklist"), (_make_blob_result(b"\x01\x02"), b"\x01\x02")],
    )
    async def test_manifest_resource_is_fetched_only_on_request(
        self, descriptor: MCPListedSkill, client: AsyncMock, result: ReadResourceResult, expected: str | bytes
    ) -> None:
        assert isinstance(descriptor.resources, list)
        data = expected.encode() if isinstance(expected, str) else expected
        descriptor.resources[1].size = len(data)
        descriptor.resources[1].digest = "sha256:" + hashlib.sha256(data).hexdigest()
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        client.read_resource.return_value = result
        client.read_resource.assert_not_awaited()

        resource = await skill.get_resource("references\\checklist.md")
        assert isinstance(resource, MCPSkillResource)
        assert await resource.read() == expected
        client.read_resource.assert_awaited_once_with(
            "skill://unit-converter/references/checklist.md", cache_mode="use"
        )
        await resource.read()
        assert client.read_resource.await_count == 1

    @pytest.mark.parametrize(
        ("name", "listed_uri"),
        [
            ("references/guide to AI.md", "skill://unit-converter/references/guide%20to%20AI.md"),
            ("references/naïve.md", "skill://unit-converter/references/na%C3%AFve.md"),
            ("references/guide%20to%20AI.md", "skill://unit-converter/references/guide%20to%20AI.md"),
            ("references/plain name.md", "skill://unit-converter/references/plain name.md"),
        ],
    )
    async def test_resource_names_match_escaped_or_literal_manifest_uri(
        self, descriptor: MCPListedSkill, client: AsyncMock, name: str, listed_uri: str
    ) -> None:
        assert isinstance(descriptor.resources, list)
        descriptor.resources.append(
            MCPListedSkillResource(
                uri=listed_uri,
                digest="sha256:" + hashlib.sha256(LISTED_SKILL_MD.encode()).hexdigest(),
                size=len(LISTED_SKILL_MD.encode()),
            )
        )
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)

        assert await skill.get_resource(name) is not None
        client.read_resource.assert_awaited_once_with(listed_uri, cache_mode="use")

    @pytest.mark.parametrize(
        "name",
        ["./references/checklist.md", "references/./checklist.md", ".\\references\\checklist.md"],
    )
    async def test_current_directory_segments_resolve_to_the_listed_uri(
        self, descriptor: MCPListedSkill, client: AsyncMock, name: str
    ) -> None:
        client.read_resource.return_value = _make_text_result("Checklist")
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)

        resource = await skill.get_resource(name)
        assert resource is not None
        assert await resource.read() == "Checklist"
        client.read_resource.assert_awaited_once_with(
            "skill://unit-converter/references/checklist.md", cache_mode="use"
        )

    @pytest.mark.parametrize(
        "name",
        [
            "",
            " ",
            "references/unlisted.md",
            "references/checklist.md?other=1",
            "references/checklist.md#fragment",
            "references/%63hecklist.md",
            "../escape.md",
            "references/../../escape.md",
            "%252e%252e/escape.md",
            "%252e%252e%255cescape.md",
            "/references/checklist.md",
            "skill://other/references/checklist.md",
            "references/\x00checklist.md",
            "references/%250achecklist.md",
            _encode(33),
        ],
    )
    async def test_unlisted_and_unsafe_names_never_reach_server(
        self, descriptor: MCPListedSkill, client: AsyncMock, name: str
    ) -> None:
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        assert await skill.get_resource(name) is None
        client.read_resource.assert_not_awaited()

    @pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
    async def test_unlisted_resource_rejection_log_redacts_name(
        self,
        descriptor: MCPListedSkill,
        client: AsyncMock,
        span_exporter: Any,
        enable_sensitive_data: bool,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        with caplog.at_level("DEBUG", logger="agent_framework"):
            assert await skill.get_resource("references/private-customer.md") is None

        assert "absent from its static manifest" in caplog.text
        assert ("private-customer" in caplog.text) is enable_sensitive_data

    async def test_manifest_mutation_does_not_authorize_another_resource(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        unlisted = MCPListedSkillResource(
            uri="skill://unit-converter/unlisted.md",
            digest="sha256:" + hashlib.sha256(b"unlisted").hexdigest(),
            size=len(b"unlisted"),
        )
        assert isinstance(descriptor.resources, list)
        descriptor.resources.append(unlisted)
        snapshot = skill.advertised_skill
        assert isinstance(snapshot.resources, list)
        snapshot.resources.append(unlisted)
        descriptor.uri = "skill://other/SKILL.md"
        snapshot.uri = "skill://other/SKILL.md"
        assert await skill.get_resource("unlisted.md") is None
        client.read_resource.return_value = _make_text_result("Checklist")
        assert await skill.get_resource("references/checklist.md") is not None
        client.read_resource.assert_awaited_once_with(
            "skill://unit-converter/references/checklist.md", cache_mode="use"
        )
        client.read_resource.return_value = _make_text_result(LISTED_SKILL_MD)
        await skill.get_content()
        client.read_resource.assert_awaited_with("skill://unit-converter/SKILL.md", cache_mode="use")

    async def test_same_uri_on_different_connections_preserves_provenance(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        other_content = LISTED_SKILL_MD + "\nOther server"
        other_descriptor = descriptor.model_copy(deep=True)
        assert isinstance(other_descriptor.resources, list)
        other_descriptor.resources[0].size = len(other_content.encode())
        other_descriptor.resources[0].digest = "sha256:" + hashlib.sha256(other_content.encode()).hexdigest()
        other_descriptor.resources[1].size = len(b"Other resource")
        other_descriptor.resources[1].digest = "sha256:" + hashlib.sha256(b"Other resource").hexdigest()
        other_client = AsyncMock(spec=Client)
        other_client.read_resource.side_effect = [
            _make_text_result(other_content, uri=descriptor.uri),
            _make_text_result("Other resource", uri="skill://unit-converter/references/checklist.md"),
        ]
        first = _ListedMCPSkill(descriptor, server_name="first", client=client)
        second = _ListedMCPSkill(other_descriptor, server_name="second", client=other_client)
        assert await first.get_content() == LISTED_SKILL_MD
        assert await second.get_content() == other_content
        assert first.server_name != second.server_name
        assert first.skill_uri == second.skill_uri

        client.read_resource.return_value = _make_text_result("Checklist")
        first_resource = await first.get_resource("references/checklist.md")
        second_resource = await second.get_resource("references/checklist.md")
        assert first_resource is not None and second_resource is not None
        assert await first_resource.read() == "Checklist"
        assert await second_resource.read() == "Other resource"

    async def test_borrows_client_without_entering_or_closing(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        client.read_resource.side_effect = [_make_text_result(LISTED_SKILL_MD), _make_text_result("Checklist")]
        await skill.get_content()
        await skill.get_resource("references/checklist.md")
        client.__aenter__.assert_not_awaited()
        client.__aexit__.assert_not_awaited()

    async def test_failed_content_read_is_not_cached(self, descriptor: MCPListedSkill, client: AsyncMock) -> None:
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        client.read_resource.side_effect = RuntimeError("Connection closed")
        with pytest.raises(RuntimeError, match="Connection closed"):
            await skill.get_content()
        _echo_requested_uri(client)
        assert await skill.get_content() == LISTED_SKILL_MD

    async def test_skill_uri_absent_from_manifest_is_never_read(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        assert isinstance(descriptor.resources, list)
        unvalidated = MCPListedSkill.model_construct(
            uri=descriptor.uri,
            frontmatter=descriptor.frontmatter,
            resources=[resource for resource in descriptor.resources if resource.uri != descriptor.uri],
            meta=None,
        )
        skill = _ListedMCPSkill(unvalidated, server_name="origin", client=client)
        with pytest.raises(ValueError, match="static resource manifest"):
            await skill.get_content()
        client.read_resource.return_value = _make_text_result("Checklist")
        assert await skill.get_resource("references/checklist.md") is not None
        client.read_resource.assert_awaited_once_with(
            "skill://unit-converter/references/checklist.md", cache_mode="use"
        )

    async def test_dynamic_manifest_reads_safe_relative_paths_on_demand(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        descriptor.resources = "dynamic"
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)

        assert await skill.get_resource("references/unlisted.md") is not None
        client.read_resource.assert_awaited_once_with("skill://unit-converter/references/unlisted.md", cache_mode="use")

        for unsafe in ("../other/SKILL.md", "/etc/passwd", "%2e%2e/x", "https://example.com/x"):
            assert await skill.get_resource(unsafe) is None
        client.read_resource.assert_awaited_once()

    @pytest.mark.parametrize(
        "block_uris",
        [
            pytest.param(["skill://other/SKILL.md"], id="mismatched"),
            pytest.param(["{uri}", "skill://other/SKILL.md"], id="extra"),
            pytest.param(["{uri}/"], id="not-exact"),
        ],
    )
    async def test_content_blocks_for_another_uri_are_rejected_and_not_cached(
        self, descriptor: MCPListedSkill, client: AsyncMock, block_uris: list[str]
    ) -> None:
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        client.read_resource.side_effect = None
        client.read_resource.return_value = ReadResourceResult(
            contents=[
                TextResourceContents(uri=block_uri.format(uri=descriptor.uri), text=LISTED_SKILL_MD)
                for block_uri in block_uris
            ]
        )

        with pytest.raises(ValueError, match="different URI"):
            await skill.get_content()

        client.read_resource.return_value = _make_text_result(LISTED_SKILL_MD)
        _echo_requested_uri(client)
        assert await skill.get_content() == LISTED_SKILL_MD
        assert client.read_resource.await_count == 2

    @pytest.mark.parametrize(
        "block_uris",
        [
            pytest.param(["skill://unit-converter/SKILL.md"], id="mismatched"),
            pytest.param(["{uri}", "skill://unit-converter/SKILL.md"], id="extra"),
        ],
    )
    async def test_resource_blocks_for_another_uri_are_rejected(
        self, descriptor: MCPListedSkill, client: AsyncMock, block_uris: list[str]
    ) -> None:
        resource_uri = "skill://unit-converter/references/checklist.md"
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        client.read_resource.side_effect = None
        client.read_resource.return_value = ReadResourceResult(
            contents=[
                TextResourceContents(uri=block_uri.format(uri=resource_uri), text="Checklist")
                for block_uri in block_uris
            ]
        )

        with pytest.raises(ValueError, match="different URI"):
            await skill.get_resource("references/checklist.md")

    @pytest.mark.parametrize("read", ["content", "resource"])
    async def test_dynamic_manifest_rejects_blocks_for_another_uri(
        self, descriptor: MCPListedSkill, client: AsyncMock, read: str
    ) -> None:
        descriptor.resources = "dynamic"
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        client.read_resource.side_effect = None
        client.read_resource.return_value = _make_text_result(LISTED_SKILL_MD, uri="skill://other/SKILL.md")

        with pytest.raises(ValueError, match="different URI"):
            if read == "content":
                await skill.get_content()
            else:
                await skill.get_resource("references/checklist.md")

        if read == "content":
            _echo_requested_uri(client)
            assert await skill.get_content() == LISTED_SKILL_MD

    @pytest.mark.parametrize(
        ("name", "escaped_path"),
        [
            ("references/my notes #1.md", "references/my%20notes%20%231.md"),
            ("references/guide%20to AI.md", "references/guide%20to%20AI.md"),
            ("references/100% ready%2G.md", "references/100%25%20ready%252G.md"),
        ],
    )
    async def test_dynamic_manifest_escapes_resource_path_segments(
        self, descriptor: MCPListedSkill, client: AsyncMock, name: str, escaped_path: str
    ) -> None:
        descriptor.resources = "dynamic"
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)

        assert await skill.get_resource(name) is not None
        client.read_resource.assert_awaited_once_with(f"skill://unit-converter/{escaped_path}", cache_mode="use")

    @pytest.mark.parametrize("dynamic", [False, True], ids=["static", "dynamic"])
    async def test_supporting_resource_tool_leaves_instructions_to_load_skill(
        self, descriptor: MCPListedSkill, client: AsyncMock, dynamic: bool
    ) -> None:
        supporting_uri = "skill://unit-converter/references/SKILL.md"
        if dynamic:
            descriptor.resources = "dynamic"
        else:
            assert isinstance(descriptor.resources, list)
            descriptor.resources.append(
                MCPListedSkillResource(
                    uri=supporting_uri,
                    digest="sha256:" + hashlib.sha256(b"Supporting content.").hexdigest(),
                    size=len(b"Supporting content."),
                )
            )
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        provider = SkillsProvider([skill], disable_read_skill_resource_approval=True)
        _, _, tools = await provider._create_context(_SOURCE_CTX)  # pyright: ignore[reportPrivateUsage]
        tools_by_name = {tool.name: tool for tool in tools}
        read_tool = tools_by_name["read_skill_resource"]

        assert read_tool.approval_mode == "never_require"
        assert tools_by_name["load_skill"].approval_mode == "always_require"
        for name in ("SKILL.md", "./SKILL.md", "%53KILL.md", "SKILL.md?version=1", "SKILL.md#instructions"):
            result = await _invoke_skill_tool(read_tool, skill_name="unit-converter", resource_name=name)
            assert result[0].text == f"Error: Resource '{name}' not found in skill 'unit-converter'."
        client.read_resource.assert_not_awaited()

        client.read_resource.return_value = _make_text_result("Supporting content.", uri=supporting_uri)
        result = await _invoke_skill_tool(read_tool, skill_name="unit-converter", resource_name="references/SKILL.md")
        assert result[0].text == "Supporting content."
        client.read_resource.assert_awaited_once_with(supporting_uri, cache_mode="use")

    async def test_directory_capability_requires_literal_true_and_dynamic_manifest(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        from mcp.extensions.skills.types import EXTENSION_ID

        descriptor.resources = "dynamic"
        client.server_capabilities = type("Capabilities", (), {"extensions": {EXTENSION_ID: {"directoryRead": 1}}})()
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        assert not skill.supports_directory_listing

        client.server_capabilities.extensions[EXTENSION_ID]["directoryRead"] = True
        assert skill.supports_directory_listing

        descriptor.resources = []
        static_skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        assert not static_skill.supports_directory_listing

    async def test_directory_listing_rejects_encoded_escape_and_does_not_read_file_content(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        from types import SimpleNamespace

        from mcp.extensions.skills.types import EXTENSION_ID

        descriptor.resources = "dynamic"
        client.server_capabilities = SimpleNamespace(extensions={EXTENSION_ID: {"directoryRead": True}})
        read_directory = AsyncMock(
            return_value=ReadResourceDirectoryResult(
                resources=[
                    Resource(
                        uri="skill://unit-converter/%252e%252e",
                        name="escape",
                        mime_type="text/plain",
                    )
                ]
            )
        )
        client.request = read_directory
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)

        with pytest.raises(ValueError, match="unsafe child path"):
            await skill.list_directory()
        with pytest.raises(ValueError, match="unsafe path components"):
            await skill.list_directory("../other")
        with pytest.raises(ValueError, match="metadata limit"):
            await skill.list_directory("x" * (64 * 1024 + 1))

        assert read_directory.await_count == 1
        client.read_resource.assert_not_awaited()
        assert skill._resource_sizes == {}

    async def test_directory_listing_bounds_serialized_metadata(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        from types import SimpleNamespace

        from mcp.extensions.skills.types import EXTENSION_ID

        descriptor.resources = "dynamic"
        client.server_capabilities = SimpleNamespace(extensions={EXTENSION_ID: {"directoryRead": True}})
        client.request = AsyncMock(
            return_value=ReadResourceDirectoryResult(
                resources=[
                    Resource(
                        uri=f"skill://unit-converter/{'x' * (64 * 1024)}",
                        name="large-name",
                        mime_type="text/plain",
                    )
                ]
            )
        )
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)

        with (
            patch("agent_framework._skills._fully_unquote", wraps=_fully_unquote) as unquote,
            # The SDK's directory-result validation and MAF's own per-URI bound both reject before decoding.
            pytest.raises(ValueError, match="metadata exceeds|longer than 65536 characters"),
        ):
            await skill.list_directory()
        assert all("x" * 1024 not in unquote_call.args[0] for unquote_call in unquote.call_args_list)

    async def test_directory_listing_enforces_cumulative_limits(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        from types import SimpleNamespace

        from mcp.extensions.skills.types import EXTENSION_ID

        descriptor.resources = "dynamic"
        client.server_capabilities = SimpleNamespace(extensions={EXTENSION_ID: {"directoryRead": True}})
        read_directory = AsyncMock(
            side_effect=[
                ReadResourceDirectoryResult(
                    resources=[
                        Resource(
                            uri="skill://unit-converter/first.txt", name="first.txt", mime_type="text/plain", size=6
                        )
                    ]
                ),
                ReadResourceDirectoryResult(
                    resources=[
                        Resource(
                            uri="skill://unit-converter/nested/second.txt",
                            name="second.txt",
                            mime_type="text/plain",
                            size=5,
                        )
                    ]
                ),
            ]
        )
        client.request = read_directory
        skill = _ListedMCPSkill(
            descriptor,
            server_name="origin",
            client=client,
            max_skill_resources=3,
            max_skill_size_bytes=10,
        )

        await skill.list_directory()
        with pytest.raises(ValueError, match="max_skill_size_bytes=10"):
            await skill.list_directory("nested")

        assert skill._directory_resource_uris == {"skill://unit-converter/first.txt"}
        assert skill._directory_resource_sizes == {"skill://unit-converter/first.txt": 6}
        assert skill._resource_sizes == {}

    async def test_directory_listing_enforces_cumulative_resource_count(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        from types import SimpleNamespace

        from mcp.extensions.skills.types import EXTENSION_ID

        descriptor.resources = "dynamic"
        client.server_capabilities = SimpleNamespace(extensions={EXTENSION_ID: {"directoryRead": True}})
        client.request = AsyncMock(
            side_effect=[
                ReadResourceDirectoryResult(
                    resources=[
                        Resource(uri="skill://unit-converter/first.txt", name="first.txt", mime_type="text/plain")
                    ]
                ),
                ReadResourceDirectoryResult(
                    resources=[
                        Resource(
                            uri="skill://unit-converter/nested/second.txt",
                            name="second.txt",
                            mime_type="text/plain",
                        )
                    ]
                ),
            ]
        )
        skill = _ListedMCPSkill(
            descriptor,
            server_name="origin",
            client=client,
            max_skill_resources=2,
        )

        await skill.list_directory()
        with pytest.raises(ValueError, match="max_skill_resources=2"):
            await skill.list_directory("nested")

        assert skill._directory_resource_uris == {"skill://unit-converter/first.txt"}

    async def test_directory_listing_trailing_slash_returns_readable_paths(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        from types import SimpleNamespace

        from mcp.extensions.skills.types import EXTENSION_ID

        descriptor.resources = "dynamic"
        client.server_capabilities = SimpleNamespace(extensions={EXTENSION_ID: {"directoryRead": True}})
        read_directory = AsyncMock(
            return_value=ReadResourceDirectoryResult(
                resources=[
                    Resource(
                        uri="skill://unit-converter/templates/basic.md",
                        name="basic.md",
                        mime_type="text/markdown",
                    )
                ]
            )
        )
        client.request = read_directory
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)

        listing = json.loads(await skill.list_directory("templates/"))

        read_directory.assert_awaited_once()
        assert read_directory.await_args is not None
        assert read_directory.await_args.args[1].uri == "skill://unit-converter/templates"
        assert listing["directory"] == "templates"
        assert listing["entries"] == [{"path": "templates/basic.md", "type": "file"}]

    @pytest.mark.parametrize(
        "skill_uri",
        ["skill://catalog/unit-converter//SKILL.md", "skill://catalog/unit-converter%2F/SKILL.md"],
    )
    async def test_directory_listing_rejects_roots_with_empty_segments(
        self, descriptor: MCPListedSkill, client: AsyncMock, skill_uri: str
    ) -> None:
        from types import SimpleNamespace

        from mcp.extensions.skills.types import EXTENSION_ID

        descriptor.uri = skill_uri
        descriptor.resources = "dynamic"
        client.server_capabilities = SimpleNamespace(extensions={EXTENSION_ID: {"directoryRead": True}})
        read_directory = AsyncMock(return_value=ReadResourceDirectoryResult(resources=[]))
        client.request = read_directory
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)

        with pytest.raises(ValueError, match="cannot be represented safely"):
            await skill.list_directory()
        read_directory.assert_not_awaited()

    async def test_directory_listing_enforces_entry_and_declared_size_limits(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        from types import SimpleNamespace

        from mcp.extensions.skills.types import EXTENSION_ID

        descriptor.resources = "dynamic"
        client.server_capabilities = SimpleNamespace(extensions={EXTENSION_ID: {"directoryRead": True}})
        oversized_entries = AsyncMock(
            return_value=ReadResourceDirectoryResult(
                resources=[
                    Resource(
                        uri=f"skill://unit-converter/file-{index}.txt",
                        name=f"file-{index}.txt",
                        mime_type="text/plain",
                    )
                    for index in range(2)
                ]
                # The count limit must reject before any per-entry URI validation.
                + [Resource(uri="skill://unit-converter/a%2fb", name="escape.txt", mime_type="text/plain")]
            )
        )
        client.request = oversized_entries
        count_limited = _ListedMCPSkill(
            descriptor,
            server_name="origin",
            client=client,
            max_skill_resources=2,
        )
        with pytest.raises(ValueError, match="max_skill_resources=2"):
            await count_limited.list_directory()

        oversized_bytes = AsyncMock(
            return_value=ReadResourceDirectoryResult(
                resources=[
                    Resource(
                        uri="skill://unit-converter/large.txt",
                        name="large.txt",
                        mime_type="text/plain",
                        size=11,
                    )
                ]
            )
        )
        client.request = oversized_bytes
        size_limited = _ListedMCPSkill(
            descriptor,
            server_name="origin",
            client=client,
            max_skill_size_bytes=10,
        )
        with pytest.raises(ValueError, match="max_skill_size_bytes=10"):
            await size_limited.list_directory()
        assert size_limited._resource_sizes == {}
        client.read_resource.assert_not_awaited()

    async def test_directory_listing_timeout_covers_the_sdk_call(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        from types import SimpleNamespace

        from mcp.extensions.skills.types import EXTENSION_ID

        descriptor.resources = "dynamic"
        client.server_capabilities = SimpleNamespace(extensions={EXTENSION_ID: {"directoryRead": True}})

        async def slow_read_directory(*_args: Any) -> ReadResourceDirectoryResult:
            await asyncio.Event().wait()
            return ReadResourceDirectoryResult(resources=[])

        client.request = AsyncMock(side_effect=slow_read_directory)
        skill = _ListedMCPSkill(
            descriptor,
            server_name="origin",
            client=client,
            directory_read_timeout=1,
        )
        with pytest.raises(TimeoutError, match="directory listing exceeded"):
            await skill.list_directory()

    @pytest.mark.parametrize(
        ("resource_limit", "size_adjustment", "error"),
        [(1, 0, "max_skill_resources"), (2, -1, "max_skill_size_bytes")],
    )
    def test_static_manifest_rejects_exceeded_limits_before_read(
        self,
        descriptor: MCPListedSkill,
        client: AsyncMock,
        resource_limit: int,
        size_adjustment: int,
        error: str,
    ) -> None:
        assert isinstance(descriptor.resources, list)
        total_size = sum(resource.size for resource in descriptor.resources)
        with pytest.raises(ValueError, match=error):
            _ListedMCPSkill(
                descriptor,
                server_name="origin",
                client=client,
                max_skill_resources=resource_limit,
                max_skill_size_bytes=total_size + size_adjustment,
            )
        client.read_resource.assert_not_awaited()

    @pytest.mark.parametrize("invalid", ["size", "digest"])
    def test_static_manifest_rejects_invalid_integrity_metadata(
        self, descriptor: MCPListedSkill, client: AsyncMock, invalid: str
    ) -> None:
        assert isinstance(descriptor.resources, list)
        if invalid == "size":
            descriptor.resources[1].size = -1
        else:
            descriptor.resources[1].digest = "md5:" + "0" * 32
        with pytest.raises(ValueError, match="invalid size or SHA-256"):
            _ListedMCPSkill(descriptor, server_name="origin", client=client)
        client.read_resource.assert_not_awaited()

    @pytest.mark.parametrize(
        "uri",
        [
            "skill://unit-converter/%252e%252e/SKILL.md",
            "skill://unit-converter/%250a/SKILL.md",
            "skill://unit-converter/SKILL.md?version=%250a",
            "skill://unit-converter/path\n/SKILL.md",
        ],
    )
    def test_unsafe_advertised_skill_uri_is_rejected(
        self, descriptor: MCPListedSkill, client: AsyncMock, uri: str
    ) -> None:
        descriptor.uri = uri
        with pytest.raises(ValueError, match="unsafe path"):
            _ListedMCPSkill(descriptor, server_name="origin", client=client)
        client.read_resource.assert_not_awaited()

    async def test_static_manifest_accepts_exact_resource_limits(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        assert isinstance(descriptor.resources, list)
        skill = _ListedMCPSkill(
            descriptor,
            server_name="origin",
            client=client,
            max_skill_resources=len(descriptor.resources),
            max_skill_size_bytes=sum(resource.size for resource in descriptor.resources),
        )
        client.read_resource.side_effect = [_make_text_result(LISTED_SKILL_MD), _make_text_result("Checklist")]
        assert await skill.get_content() == LISTED_SKILL_MD
        resource = await skill.get_resource("references/checklist.md")
        assert resource is not None
        assert await resource.read() == "Checklist"

    @pytest.mark.parametrize(
        ("result", "data", "expected"),
        [
            pytest.param(_make_text_result(""), b"", "", id="empty-text"),
            pytest.param(_make_text_result("caf\u00e9"), "caf\u00e9".encode(), "caf\u00e9", id="utf8-text"),
            pytest.param(_make_blob_result(b""), b"", b"", id="empty-blob"),
            pytest.param(
                ReadResourceResult(contents=[BlobResourceContents(uri="skill://test", blob=" AA\r\n\tE= ")]),
                b"\x00\x01",
                b"\x00\x01",
                id="blob-base64-whitespace",
            ),
        ],
    )
    async def test_verified_resource_preserves_text_and_binary_values(
        self,
        descriptor: MCPListedSkill,
        client: AsyncMock,
        result: ReadResourceResult,
        data: bytes,
        expected: str | bytes,
    ) -> None:
        assert isinstance(descriptor.resources, list)
        descriptor.resources[1].size = len(data)
        descriptor.resources[1].digest = "sha256:" + hashlib.sha256(data).hexdigest()
        client.read_resource.return_value = result
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        resource = await skill.get_resource("references/checklist.md")
        assert resource is not None
        assert await resource.read() == expected

    @pytest.mark.parametrize(
        ("result", "error"),
        [
            pytest.param(_make_empty_result(), "exactly one", id="no-blocks"),
            pytest.param(
                ReadResourceResult(
                    contents=[
                        TextResourceContents(uri="skill://test", text="one"),
                        TextResourceContents(uri="skill://test", text="two"),
                    ]
                ),
                "exactly one",
                id="multiple-text-blocks",
            ),
            pytest.param(
                ReadResourceResult(
                    contents=[
                        TextResourceContents(uri="skill://test", text="one"),
                        BlobResourceContents(uri="skill://test", blob="dHdv"),
                    ]
                ),
                "exactly one",
                id="mixed-blocks",
            ),
            pytest.param(
                ReadResourceResult(contents=[BlobResourceContents(uri="skill://test", blob="@@@")]),
                "invalid Base64",
                id="invalid-base64",
            ),
            pytest.param(
                ReadResourceResult(
                    contents=[
                        BlobResourceContents(uri="skill://test", blob="data:application/octet-stream;base64,AAE=")
                    ]
                ),
                "invalid Base64",
                id="data-uri-is-not-base64",
            ),
            pytest.param(_make_text_result("\ud800"), "invalid Unicode", id="invalid-unicode"),
        ],
    )
    async def test_invalid_resource_blocks_are_rejected(
        self, descriptor: MCPListedSkill, client: AsyncMock, result: ReadResourceResult, error: str
    ) -> None:
        client.read_resource.return_value = result
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        with pytest.raises(ValueError, match=error):
            await skill.get_resource("references/checklist.md")

    @pytest.mark.parametrize(
        ("invalid", "error"),
        [
            pytest.param("Checklist!", "byte size", id="size"),
            pytest.param("checklist", "SHA-256", id="digest"),
            pytest.param("caf\u00e9", "byte size", id="utf8-size"),
        ],
    )
    async def test_integrity_failure_does_not_cache_resource(
        self, descriptor: MCPListedSkill, client: AsyncMock, invalid: str, error: str
    ) -> None:
        client.read_resource.side_effect = [
            _make_text_result(invalid),
            _make_text_result(invalid),
            _make_text_result("Checklist"),
        ]
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        with pytest.raises(ValueError, match=error):
            await skill.get_resource("references/checklist.md")
        resource = await skill.get_resource("references/checklist.md")
        assert resource is not None
        assert await resource.read() == "Checklist"
        assert client.read_resource.await_count == 3

    async def test_persistent_mismatch_fails_after_one_refresh_read_without_changing_skill(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        client.read_resource.return_value = _make_text_result("Checklist v2")
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        with pytest.raises(ValueError, match="byte size"):
            await skill.get_resource("references/checklist.md")
        assert skill.advertised_skill == descriptor
        uri = "skill://unit-converter/references/checklist.md"
        assert client.read_resource.await_args_list == [
            call(uri, cache_mode="use"),
            call(uri, cache_mode="refresh"),
        ]
        client.extension.assert_not_called()

    async def test_oversized_stale_sdk_response_is_replaced_by_one_refresh_read(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        client.read_resource.side_effect = [
            _make_text_result("x" * 201),
            _make_text_result(LISTED_SKILL_MD),
        ]
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client, max_skill_size_bytes=200)
        assert await skill.get_content() == LISTED_SKILL_MD
        uri = descriptor.uri
        assert client.read_resource.await_args_list == [
            call(uri, cache_mode="use"),
            call(uri, cache_mode="refresh"),
        ]

    async def test_persistent_oversized_response_fails_after_one_refresh_read(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        client.read_resource.return_value = _make_text_result("x" * 201)
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client, max_skill_size_bytes=200)
        with pytest.raises(ValueError, match="maximum resource size"):
            await skill.get_content()
        assert client.read_resource.await_count == 2

    async def test_invalid_cached_blocks_are_replaced_by_one_refresh_read(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        uri = "skill://unit-converter/references/checklist.md"
        client.read_resource.side_effect = [
            ReadResourceResult(
                contents=[
                    TextResourceContents(uri=uri, text="Check"),
                    TextResourceContents(uri=uri, text="list"),
                ]
            ),
            _make_text_result("Checklist"),
        ]
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        resource = await skill.get_resource("references/checklist.md")
        assert resource is not None
        assert await resource.read() == "Checklist"
        assert client.read_resource.await_args_list == [
            call(uri, cache_mode="use"),
            call(uri, cache_mode="refresh"),
        ]

    async def test_persistent_invalid_blocks_fail_after_one_refresh_read(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        client.read_resource.return_value = ReadResourceResult(contents=[])
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        with pytest.raises(ValueError, match="exactly one"):
            await skill.get_resource("references/checklist.md")
        assert client.read_resource.await_count == 2

    async def test_transport_and_adapter_errors_are_not_retried(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        client.read_resource.side_effect = ValueError("transport failed")
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        with pytest.raises(ValueError, match="transport failed"):
            await skill.get_resource("references/checklist.md")
        assert client.read_resource.await_count == 1

        def failing_adapter(_result: ReadResourceResult) -> Any:
            raise ValueError("adapter failed")

        adapter_client = AsyncMock(
            spec=Client, read_resource=_RequestedURIReadMock(return_value=_make_text_result("Checklist"))
        )
        _echo_requested_uri(adapter_client)
        adapted = _ListedMCPSkill(
            descriptor, server_name="origin", client=adapter_client, _result_adapter_factory=failing_adapter
        )
        with pytest.raises(ValueError, match="adapter failed"):
            await adapted.get_resource("references/checklist.md")
        assert adapter_client.read_resource.await_count == 1

    async def test_stale_sdk_response_is_replaced_by_one_refresh_read(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        client.read_resource.side_effect = [_make_text_result("Checklist v0"), _make_text_result("Checklist")]
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        resource = await skill.get_resource("references/checklist.md")
        assert resource is not None
        assert await resource.read() == "Checklist"
        uri = "skill://unit-converter/references/checklist.md"
        assert client.read_resource.await_args_list == [
            call(uri, cache_mode="use"),
            call(uri, cache_mode="refresh"),
        ]

    async def test_mismatch_logs_redact_resource_uri(
        self, descriptor: MCPListedSkill, client: AsyncMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        client.read_resource.return_value = _make_text_result("Checklist v2")
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        with caplog.at_level(logging.DEBUG), pytest.raises(ValueError, match="byte size"):
            await skill.get_resource("references/checklist.md")
        assert "differs from its listing" in caplog.text
        assert "skill://" not in caplog.text

    def test_unsafe_advertised_uri_is_not_logged(
        self, descriptor: MCPListedSkill, caplog: pytest.LogCaptureFixture
    ) -> None:
        descriptor.uri = "skill://unit-converter/secret-tenant/.%09./SKILL.md"
        with caplog.at_level(logging.DEBUG), pytest.raises(ValueError, match="unsafe path components"):
            _ListedMCPSkill(descriptor, server_name="origin", client=AsyncMock(spec=Client))
        assert "unsafe path components" in caplog.text
        assert "secret-tenant" not in caplog.text

    async def test_blob_whitespace_is_normalized_across_chunks_and_bounded(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        descriptor.resources = "dynamic"
        data = bytes(range(256)) * 512
        encoded = base64.b64encode(data).decode()
        blob = "\r\n".join(encoded[i : i + 76] for i in range(0, len(encoded), 76))
        client.read_resource.return_value = ReadResourceResult(
            contents=[BlobResourceContents(uri="skill://unit-converter/data.bin", blob=blob)]
        )
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client, max_skill_size_bytes=len(data))
        resource = await skill.get_resource("data.bin")
        assert resource is not None
        assert await resource.read() == data
        small = _ListedMCPSkill(descriptor, server_name="origin", client=client, max_skill_size_bytes=len(data) - 3)
        with pytest.raises(ValueError, match="maximum resource size"):
            await small.get_resource("data.bin")

    async def test_skill_md_requires_text_content(self, descriptor: MCPListedSkill, client: AsyncMock) -> None:
        client.read_resource.return_value = _make_blob_result(LISTED_SKILL_MD.encode())
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        with pytest.raises(ValueError, match="returned no text content for SKILL.md"):
            await skill.get_content()

    @pytest.mark.parametrize(
        "invalid",
        [
            pytest.param(LISTED_SKILL_MD.replace("owner: example", "owner: other"), id="changed-nested-field"),
            pytest.param(LISTED_SKILL_MD.replace("allowed-tools: shell\n", ""), id="missing-field"),
            pytest.param(LISTED_SKILL_MD.replace("owner: example", "owner: example\n  extra: true"), id="extra-field"),
        ],
    )
    async def test_skill_md_frontmatter_mismatch_is_rejected(
        self, descriptor: MCPListedSkill, client: AsyncMock, invalid: str
    ) -> None:
        assert isinstance(descriptor.resources, list)
        descriptor.resources[0].size = len(invalid.encode())
        descriptor.resources[0].digest = "sha256:" + hashlib.sha256(invalid.encode()).hexdigest()
        client.read_resource.return_value = _make_text_result(invalid)
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        with pytest.raises(ValueError, match="frontmatter that differs"):
            await skill.get_content()

    async def test_skill_md_frontmatter_accepts_cr_line_breaks(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        content = "\ufeff" + LISTED_SKILL_MD.replace("\n", "\r")
        assert isinstance(descriptor.resources, list)
        descriptor.resources[0].size = len(content.encode())
        descriptor.resources[0].digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
        client.read_resource.return_value = _make_text_result(content)
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        assert await skill.get_content() == content

    @pytest.mark.parametrize(
        ("body", "valid"),
        [
            pytest.param("", True, id="closing-delimiter-at-end"),
            pytest.param("\r\n" + "line\r\n" * 10_000, True, id="large-crlf-body"),
            pytest.param(None, False, id="unterminated"),
        ],
    )
    async def test_skill_md_frontmatter_delimiter_scanning(
        self, descriptor: MCPListedSkill, client: AsyncMock, body: str | None, valid: bool
    ) -> None:
        closing = LISTED_SKILL_MD.index("\n---", 4) + 1
        content = LISTED_SKILL_MD[:closing] + "---" + body if body is not None else LISTED_SKILL_MD[:closing]
        assert isinstance(descriptor.resources, list)
        descriptor.resources[0].size = len(content.encode())
        descriptor.resources[0].digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
        client.read_resource.return_value = _make_text_result(content)
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        if valid:
            assert await skill.get_content() == content
        else:
            with pytest.raises(ValueError, match="no valid frontmatter"):
                await skill.get_content()

    async def test_skill_md_frontmatter_compares_floats_as_json_doubles(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        content = LISTED_SKILL_MD.replace("owner: example", "owner: example\n  ratio: 0.30000000000000004")
        descriptor.frontmatter["metadata"]["ratio"] = 0.1 + 0.2
        assert isinstance(descriptor.resources, list)
        descriptor.resources[0].size = len(content.encode())
        descriptor.resources[0].digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
        client.read_resource.return_value = _make_text_result(content)
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        assert await skill.get_content() == content

    @pytest.mark.parametrize(
        "name",
        ["./SKILL.md", "%53KILL.md", "%2553KILL.md", "SKILL.md?version=1", "SKILL.md#part"],
    )
    async def test_get_resource_excludes_skill_md_and_its_aliases(
        self, descriptor: MCPListedSkill, client: AsyncMock, name: str
    ) -> None:
        assert isinstance(descriptor.resources, list)
        descriptor.resources.append(
            MCPListedSkillResource(
                uri=f"skill://unit-converter/{name}",
                digest="sha256:" + hashlib.sha256(b"alias").hexdigest(),
                size=len(b"alias"),
            )
        )
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        assert await skill.get_resource("SKILL.md") is None
        assert await skill.get_resource(name) is None
        client.read_resource.assert_not_awaited()

    async def test_nested_skill_md_is_a_supporting_resource(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        assert isinstance(descriptor.resources, list)
        descriptor.resources.append(
            MCPListedSkillResource(
                uri="skill://unit-converter/references/SKILL.md",
                digest="sha256:" + hashlib.sha256(b"Checklist").hexdigest(),
                size=len(b"Checklist"),
            )
        )
        client.read_resource.return_value = _make_text_result("Checklist")
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        resource = await skill.get_resource("references/SKILL.md")
        assert resource is not None
        assert await resource.read() == "Checklist"

    async def test_full_frontmatter_matches_with_json_scalar_semantics(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        content = LISTED_SKILL_MD.replace(
            "  owner: example\n",
            '  owner: example\n  emoji: "\\U0001F600"\n  settings: [true, null, 1.0, 1.50, yes, "true", 01]\n',
        )
        descriptor.frontmatter["metadata"]["emoji"] = "\U0001f600"
        descriptor.frontmatter["metadata"]["settings"] = [True, None, 1, 1.5, "yes", "true", "01"]
        assert isinstance(descriptor.resources, list)
        descriptor.resources[0].size = len(content.encode())
        descriptor.resources[0].digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
        client.read_resource.return_value = _make_text_result(content)
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        assert await skill.get_content() == content
        assert skill.frontmatter.allowed_tools is None
        assert await skill.get_script("shell") is None

    @pytest.mark.parametrize(
        ("advertised", "yaml_value"),
        [
            pytest.param(True, "1", id="boolean-is-not-number"),
            pytest.param(False, "0", id="false-is-not-zero"),
            pytest.param("42", "42", id="string-is-not-number"),
            pytest.param(True, '"true"', id="quoted-boolean-is-string"),
            pytest.param(["a", "b"], "[b, a]", id="array-order"),
            pytest.param({"nested": {"flag": True}}, "{nested: {flag: false}}", id="nested-value"),
        ],
    )
    async def test_frontmatter_deep_comparison_rejects_type_and_value_changes(
        self, descriptor: MCPListedSkill, client: AsyncMock, advertised: Any, yaml_value: str
    ) -> None:
        content = LISTED_SKILL_MD.replace(
            "  owner: example\n",
            f"  owner: example\nextra: {yaml_value}\n",
        )
        descriptor.frontmatter["extra"] = advertised
        assert isinstance(descriptor.resources, list)
        descriptor.resources[0].size = len(content.encode())
        descriptor.resources[0].digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
        client.read_resource.return_value = _make_text_result(content)
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        with pytest.raises(ValueError, match="frontmatter that differs"):
            await skill.get_content()

    @pytest.mark.parametrize(
        "invalid_field",
        [
            pytest.param("duplicate: one\nduplicate: two", id="duplicate-key"),
            pytest.param("extra: &anchor text", id="anchor"),
            pytest.param("extra: *missing", id="alias"),
            pytest.param("extra: !!str text", id="tag"),
            pytest.param("extra: {<<: text}", id="merge-key"),
            pytest.param(r'extra: "\uD800"', id="surrogate-escape"),
            pytest.param("extra: " + "[" * 64 + "null" + "]" * 64, id="too-deep"),
        ],
    )
    async def test_invalid_frontmatter_is_rejected(
        self, descriptor: MCPListedSkill, client: AsyncMock, invalid_field: str
    ) -> None:
        content = LISTED_SKILL_MD.replace("  owner: example\n", f"  owner: example\n{invalid_field}\n")
        assert isinstance(descriptor.resources, list)
        descriptor.resources[0].size = len(content.encode())
        descriptor.resources[0].digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
        client.read_resource.return_value = _make_text_result(content)
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        with pytest.raises(ValueError, match="invalid frontmatter"):
            await skill.get_content()

    async def test_frontmatter_accepts_the_maximum_nesting_depth(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        nested = "[" * 63 + "null" + "]" * 63
        content = LISTED_SKILL_MD.replace("  owner: example\n", f"  owner: example\nextra: {nested}\n")
        descriptor.frontmatter["extra"] = json.loads(nested)
        assert isinstance(descriptor.resources, list)
        descriptor.resources[0].size = len(content.encode())
        descriptor.resources[0].digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
        client.read_resource.return_value = _make_text_result(content)
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
        assert await skill.get_content() == content

    async def test_invalid_content_is_not_cached_or_charged_on_retry(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        descriptor.resources = "dynamic"
        invalid = LISTED_SKILL_MD.replace("owner: example", "owner: changed")
        client.read_resource.side_effect = [
            _make_text_result(invalid),
            _make_text_result(invalid),
            _make_text_result(LISTED_SKILL_MD),
        ]
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client, max_skill_size_bytes=200)
        with pytest.raises(ValueError, match="frontmatter that differs"):
            await skill.get_content()
        assert await skill.get_content() == LISTED_SKILL_MD
        assert client.read_resource.await_count == 3

    async def test_dynamic_repeated_reads_do_not_double_count_budget(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        descriptor.resources = "dynamic"
        resource_uri = "skill://unit-converter/checklist.md"
        md_size = len(LISTED_SKILL_MD.encode())
        responses = {descriptor.uri: _make_text_result(LISTED_SKILL_MD), resource_uri: _make_text_result("Checklist")}
        client.read_resource.side_effect = lambda uri, **_: responses[uri]
        skill = _ListedMCPSkill(
            descriptor,
            server_name="origin",
            client=client,
            max_skill_resources=2,
            max_skill_size_bytes=md_size + len(b"Checklist"),
        )
        assert await skill.get_content() == LISTED_SKILL_MD
        for _ in range(2):
            resource = await skill.get_resource("checklist.md")
            assert resource is not None
            assert await resource.read() == "Checklist"
        assert client.read_resource.await_count == 3

    @pytest.mark.parametrize("limit", ["count", "bytes"])
    async def test_dynamic_reads_enforce_resource_limits(
        self, descriptor: MCPListedSkill, client: AsyncMock, limit: str
    ) -> None:
        descriptor.resources = "dynamic"
        md_size = len(LISTED_SKILL_MD.encode())
        responses = {
            descriptor.uri: _make_text_result(LISTED_SKILL_MD),
            "skill://unit-converter/extra.txt": _make_text_result("x"),
        }
        client.read_resource.side_effect = lambda uri, **_: responses[uri]
        skill = _ListedMCPSkill(
            descriptor,
            server_name="origin",
            client=client,
            max_skill_resources=1 if limit == "count" else 2,
            max_skill_size_bytes=md_size if limit == "bytes" else md_size + 1,
        )
        assert await skill.get_content() == LISTED_SKILL_MD
        with pytest.raises(ValueError, match="max_skill_resources" if limit == "count" else "max_skill_size_bytes"):
            await skill.get_resource("extra.txt")

    async def test_concurrent_dynamic_reads_cannot_exceed_combined_budget(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        descriptor.resources = "dynamic"
        md_size = len(LISTED_SKILL_MD.encode())
        first_uri = "skill://unit-converter/first.txt"
        second_uri = "skill://unit-converter/second.txt"
        responses = {
            descriptor.uri: _make_text_result(LISTED_SKILL_MD),
            first_uri: _make_text_result("aaaa"),
            second_uri: _make_text_result("bbbb"),
        }
        client.read_resource.side_effect = lambda uri, **_: responses[uri]
        skill = _ListedMCPSkill(
            descriptor,
            server_name="origin",
            client=client,
            max_skill_size_bytes=md_size + 7,
        )
        assert await skill.get_content() == LISTED_SKILL_MD
        results = await asyncio.gather(
            skill.get_resource("first.txt"), skill.get_resource("second.txt"), return_exceptions=True
        )
        accepted = [result for result in results if isinstance(result, MCPSkillResource)]
        rejected = [result for result in results if isinstance(result, ValueError)]
        assert len(accepted) == len(rejected) == 1
        assert "max_skill_size_bytes" in str(rejected[0])
        repeated = await skill.get_resource(accepted[0].name)
        assert repeated is not None
        assert await repeated.read() == await accepted[0].read()

    async def test_adapter_failure_does_not_consume_dynamic_resource_budget(
        self, descriptor: MCPListedSkill, client: AsyncMock
    ) -> None:
        descriptor.resources = "dynamic"
        client.read_resource.return_value = _make_text_result("four")
        adapter_factory = Mock(side_effect=[RuntimeError("adapter failed"), None])
        skill = _ListedMCPSkill(
            descriptor,
            server_name="origin",
            client=client,
            max_skill_size_bytes=4,
            _result_adapter_factory=adapter_factory,
        )
        with pytest.raises(RuntimeError, match="adapter failed"):
            await skill.get_resource("first.txt")
        resource = await skill.get_resource("second.txt")
        assert resource is not None
        assert await resource.read() == "four"
        assert adapter_factory.call_count == 2

    @pytest.mark.parametrize("result", [_make_text_result("12345"), _make_blob_result(b"12345")])
    async def test_dynamic_resource_rejects_an_oversized_individual_response(
        self, descriptor: MCPListedSkill, client: AsyncMock, result: ReadResourceResult
    ) -> None:
        descriptor.resources = "dynamic"
        client.read_resource.return_value = result
        skill = _ListedMCPSkill(descriptor, server_name="origin", client=client, max_skill_size_bytes=4)
        with pytest.raises(ValueError, match="maximum resource size"):
            await skill.get_resource("data.bin")

    async def test_stale_sdk_cached_response_is_refreshed_once(self, descriptor: MCPListedSkill) -> None:
        from mcp.client.caching import CacheConfig
        from mcp.server import Server, ServerRequestContext
        from mcp.types import ReadResourceRequestParams

        content = LISTED_SKILL_MD.replace("Body content", "Body xontent")
        reads: list[str] = []

        async def read_resource(
            _ctx: ServerRequestContext[Any], params: ReadResourceRequestParams
        ) -> ReadResourceResult:
            reads.append(str(params.uri))
            return ReadResourceResult(
                contents=[TextResourceContents(uri=str(params.uri), text=content)],
                ttl_ms=60_000,
                cache_scope="private",
            )

        server = Server("cached-skills", on_read_resource=read_resource)
        async with Client(server, cache=CacheConfig()) as client:
            # An earlier read cached content that no longer matches the listing.
            await client.read_resource(descriptor.uri)
            content = LISTED_SKILL_MD
            skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
            assert await skill.get_content() == LISTED_SKILL_MD
            assert len(reads) == 2
            # The refresh read replaced the cached response, so later reads are served from the cache.
            assert await skill.get_content() == LISTED_SKILL_MD
            assert len(reads) == 2

    async def test_persistent_mismatch_with_sdk_cache_fails_after_one_refresh(self, descriptor: MCPListedSkill) -> None:
        from mcp.client.caching import CacheConfig
        from mcp.server import Server, ServerRequestContext
        from mcp.types import ReadResourceRequestParams

        reads: list[str] = []

        async def read_resource(
            _ctx: ServerRequestContext[Any], params: ReadResourceRequestParams
        ) -> ReadResourceResult:
            reads.append(str(params.uri))
            return ReadResourceResult(
                contents=[
                    TextResourceContents(
                        uri=str(params.uri), text=LISTED_SKILL_MD.replace("Body content", "Body xontent")
                    )
                ],
                ttl_ms=60_000,
                cache_scope="private",
            )

        server = Server("cached-skills", on_read_resource=read_resource)
        async with Client(server, cache=CacheConfig()) as client:
            skill = _ListedMCPSkill(descriptor, server_name="origin", client=client)
            with pytest.raises(ValueError, match="SHA-256"):
                await skill.get_content()
            assert len(reads) == 2

    async def test_sdk_private_cache_isolated_between_originating_clients(self, descriptor: MCPListedSkill) -> None:
        from mcp.client.caching import CacheConfig, InMemoryResponseCacheStore
        from mcp.server import Server, ServerRequestContext
        from mcp.types import ReadResourceRequestParams

        other_content = LISTED_SKILL_MD + "\nPrivate to the second client."
        second_descriptor = descriptor.model_copy(deep=True)
        assert isinstance(second_descriptor.resources, list)
        second_descriptor.resources[0].size = len(other_content.encode())
        second_descriptor.resources[0].digest = "sha256:" + hashlib.sha256(other_content.encode()).hexdigest()
        content = LISTED_SKILL_MD
        reads = 0

        async def read_resource(
            _ctx: ServerRequestContext[Any], params: ReadResourceRequestParams
        ) -> ReadResourceResult:
            nonlocal reads
            reads += 1
            return ReadResourceResult(
                contents=[TextResourceContents(uri=str(params.uri), text=content)],
                ttl_ms=60_000,
                cache_scope="private",
            )

        server = Server("same-server", on_read_resource=read_resource)
        store = InMemoryResponseCacheStore()
        first_cache = CacheConfig(store=store, partition="first", target_id="same-server")
        second_cache = CacheConfig(store=store, partition="second", target_id="same-server")
        async with (
            Client(server, cache=first_cache) as first_client,
            Client(server, cache=second_cache) as second_client,
        ):
            first = _ListedMCPSkill(descriptor, server_name="same-server", client=first_client)
            second = _ListedMCPSkill(second_descriptor, server_name="same-server", client=second_client)
            assert await first.get_content() == LISTED_SKILL_MD
            content = other_content
            assert await second.get_content() == other_content
            assert await first.get_content() == LISTED_SKILL_MD
            assert reads == 2


class TestMCPSkillsSource:
    """Tests for MCPSkillsSource connection handling and listed-skill resource reads."""

    _SKILL_URI = "skill://unit-converter/SKILL.md"

    async def test_high_level_client_reads_resources_with_cache(self) -> None:
        from mcp import Client
        from mcp.server import Server, ServerRequestContext
        from mcp.types import ReadResourceRequestParams

        async def read_resource(
            _ctx: ServerRequestContext[Any],
            params: ReadResourceRequestParams,
        ) -> ReadResourceResult:
            return _make_text_result(make_skill_md(), uri=str(params.uri))

        server = Server("skills-server", on_read_resource=read_resource)

        async with Client(server) as client:
            read_resource_mock = AsyncMock(wraps=client.read_resource)
            with patch.object(client, "read_resource", read_resource_mock):
                skill = _ListedMCPSkill(make_listed_skill(), server_name=None, client=client)
                content = await skill.get_content()

        assert content == make_skill_md()
        assert read_resource_mock.await_args_list == [call(self._SKILL_URI, cache_mode="use")]

    async def test_high_level_client_honors_positive_resource_ttl(self) -> None:
        from mcp import Client
        from mcp.server import Server, ServerRequestContext
        from mcp.types import ReadResourceRequestParams

        read_counts: dict[str, int] = {}

        async def read_resource(
            _ctx: ServerRequestContext[Any],
            params: ReadResourceRequestParams,
        ) -> ReadResourceResult:
            uri = str(params.uri)
            read_counts[uri] = read_counts.get(uri, 0) + 1
            return ReadResourceResult(
                contents=[TextResourceContents(uri=uri, text=make_skill_md(), mime_type="text/markdown")],
                ttl_ms=60_000,
            )

        server = Server("cached-skills-server", on_read_resource=read_resource)

        async with Client(server) as client:
            for _ in range(2):
                skill = _ListedMCPSkill(make_listed_skill(), server_name=None, client=client)
                assert await skill.get_content() == make_skill_md()

        assert read_counts == {self._SKILL_URI: 1}

    async def test_high_level_client_drives_state_only_mrtr_for_skill_resource(self) -> None:
        from mcp import Client
        from mcp.server import Server, ServerRequestContext
        from mcp.types import InputRequiredResult, ReadResourceRequestParams

        calls: list[tuple[int | str | None, str, str | None]] = []

        async def read_resource(
            ctx: ServerRequestContext[Any],
            params: ReadResourceRequestParams,
        ) -> ReadResourceResult | InputRequiredResult:
            uri = str(params.uri)
            calls.append((ctx.request_id, uri, params.request_state))
            if params.request_state is None:
                return InputRequiredResult(request_state="opaque-resource-state")
            return _make_text_result(make_skill_md(), uri=uri)

        server = Server("mrtr-skills-server", on_read_resource=read_resource)

        async with Client(server) as client:
            skill = _ListedMCPSkill(make_listed_skill(), server_name=None, client=client)
            content = await skill.get_content()

        assert content == make_skill_md()
        assert [(uri, state) for _, uri, state in calls] == [
            (self._SKILL_URI, None),
            (self._SKILL_URI, "opaque-resource-state"),
        ]
        assert calls[0][0] is not None
        assert calls[1][0] is not None
        assert calls[0][0] != calls[1][0]

    async def test_sibling_text_resource(self) -> None:
        client = make_listed_client({
            "skill://unit-converter/references/checklist.md": _make_text_result(
                "- check thing 1\n- check thing 2", uri="skill://unit-converter/references/checklist.md"
            ),
        })
        skill = (await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX))[0]
        resource = await skill.get_resource("references/checklist.md")
        assert resource is not None
        assert await resource.read() == "- check thing 1\n- check thing 2"

    async def test_sibling_binary_resource(self) -> None:
        data = bytes([0x01, 0x02, 0x03, 0x04])
        client = make_listed_client({
            "skill://unit-converter/assets/icon.bin": _make_blob_result(
                data, uri="skill://unit-converter/assets/icon.bin"
            )
        })
        skill = (await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX))[0]
        resource = await skill.get_resource("assets/icon.bin")
        assert resource is not None
        assert await resource.read() == data

    async def test_session_provider_is_resolved_on_every_discovery(self) -> None:
        old_client = make_listed_client({
            self._SKILL_URI: _make_text_result(make_skill_md() + "old body\n", uri=self._SKILL_URI)
        })
        new_client = make_listed_client({
            self._SKILL_URI: _make_text_result(make_skill_md() + "new body\n", uri=self._SKILL_URI)
        })
        current = {"client": old_client}
        source = MCPSkillsSource(session_provider=lambda: current["client"])

        old_skill = (await source.get_skills(_SOURCE_CTX))[0]
        current["client"] = new_client
        new_skill = (await source.get_skills(_SOURCE_CTX))[0]

        assert "new body" in await new_skill.get_content()
        old_client.request.assert_awaited_once()
        new_client.request.assert_awaited_once()
        assert old_skill is not new_skill

    def test_requires_exactly_one_of_client_or_session_provider(self) -> None:
        client = make_listed_client({})
        with pytest.raises(ValueError, match="exactly one"):
            MCPSkillsSource()
        with pytest.raises(ValueError, match="exactly one"):
            MCPSkillsSource(client=client, session_provider=lambda: client)

    def test_rejects_client_session(self) -> None:
        with pytest.raises(TypeError, match="ClientSession"):
            MCPSkillsSource(client=_make_client())  # type: ignore[arg-type]

    async def test_rejects_client_session_from_provider(self) -> None:
        source = MCPSkillsSource(session_provider=lambda: _make_client())  # type: ignore[arg-type,return-value]

        with pytest.raises(TypeError, match="ClientSession"):
            await source.get_skills(_SOURCE_CTX)


class TestMCPSkillsSourceExtensionDiscovery:
    """Discovery through the negotiated Skills extension."""

    _CHECKLIST_URI = "skill://unit-converter/references/checklist.md"

    _RESOURCES: ClassVar[dict[str, str]] = {
        "skill://unit-converter/SKILL.md": make_skill_md(),
        _CHECKLIST_URI: CHECKLIST_TEXT,
    }

    async def test_dynamic_directory_tool_lists_root_and_nested_children(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ReadResourceDirectoryResult

        calls: list[tuple[str, str | None]] = []
        guide_uri = "skill://unit-converter/templates/quick%20start.md"

        async def read_directory(_ctx: Any, params: Any) -> ReadResourceDirectoryResult:
            calls.append((params.uri, params.cursor))
            if params.uri == "skill://unit-converter":
                if params.cursor is None:
                    return ReadResourceDirectoryResult(
                        resources=[
                            Resource(
                                uri="skill://unit-converter/SKILL.md",
                                name="SKILL.md",
                                mime_type="text/markdown",
                                size=len(make_skill_md().encode()),
                            ),
                            Resource(
                                uri="skill://unit-converter/templates",
                                name="templates",
                                mime_type="inode/directory",
                            ),
                        ],
                        next_cursor="root-next",
                    )
                return ReadResourceDirectoryResult(
                    resources=[
                        Resource(
                            uri="skill://unit-converter/README.md",
                            name="README.md",
                            mime_type="text/markdown",
                            size=4,
                        )
                    ]
                )
            return ReadResourceDirectoryResult(
                resources=[
                    Resource(
                        uri=guide_uri,
                        name="quick start.md",
                        mime_type="text/markdown",
                        size=6,
                    )
                ]
            )

        server, reads = make_skills_server(
            {**self._RESOURCES, guide_uri: "Guide!"},
            dynamic_skills=True,
            read_directory=read_directory,
        )
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            source = MCPSkillsSource(client=client)
            skills = await source.get_skills(_SOURCE_CTX)
            assert isinstance(skills[0], _ListedMCPSkill)
            assert skills[0].supports_directory_listing

            tools = await _create_skill_tools(source)
            tool = tools[SkillsProvider.LIST_SKILL_DIRECTORY_TOOL_NAME]
            assert tool.approval_mode == "always_require"

            root = await _invoke_skill_tool(tool, skill_name="unit-converter")
            nested = await _invoke_skill_tool(
                tool,
                skill_name="unit-converter",
                directory_path="templates",
            )
            nested_listing = json.loads(nested[0].text)
            assert nested_listing["entries"] == [{"path": "templates/quick%20start.md", "type": "file", "size": 6}]
            assert reads == []
            guide = await _invoke_skill_tool(
                tools["read_skill_resource"],
                skill_name="unit-converter",
                resource_name=nested_listing["entries"][0]["path"],
            )
            assert guide[0].text == "Guide!"

        root_listing = json.loads(root[0].text)
        assert root_listing == {
            "server": "catalog",
            "skill": "unit-converter",
            "skill_uri": "skill://unit-converter/SKILL.md",
            "directory": ".",
            "entries": [
                {"path": "templates", "type": "directory"},
                {"path": "README.md", "type": "file", "size": 4},
            ],
        }
        assert calls == [
            ("skill://unit-converter", None),
            ("skill://unit-converter", "root-next"),
            ("skill://unit-converter/templates", None),
        ]
        assert reads == [guide_uri]
        call_content = Content.from_function_call(
            call_id="list-call",
            name=SkillsProvider.LIST_SKILL_DIRECTORY_TOOL_NAME,
            arguments={"skill_name": "unit-converter"},
        )
        assert not SkillsProvider.read_only_tools_auto_approval_rule(call_content)
        assert not SkillsProvider.all_tools_auto_approval_rule(call_content)

    async def test_directory_tool_is_not_offered_without_capability_or_for_secure_sources(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ReadResourceDirectoryResult

        async def read_directory(_ctx: Any, params: Any) -> ReadResourceDirectoryResult:
            return ReadResourceDirectoryResult(resources=[])

        server, _ = make_skills_server(self._RESOURCES, dynamic_skills=True)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            tools = await _create_skill_tools(MCPSkillsSource(client=client))
        assert SkillsProvider.LIST_SKILL_DIRECTORY_TOOL_NAME not in tools

        server, _ = make_skills_server(
            self._RESOURCES,
            dynamic_skills=True,
            read_directory=read_directory,
        )
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            tools = await _create_skill_tools(make_secure_skills_source(client))
        assert SkillsProvider.LIST_SKILL_DIRECTORY_TOOL_NAME not in tools

    async def test_closed_cached_client_does_not_abort_directory_tool_registration(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult, ReadResourceDirectoryResult

        from agent_framework import InMemorySkillsSource

        async def read_directory(_ctx: Any, params: Any) -> ReadResourceDirectoryResult:
            return ReadResourceDirectoryResult(
                resources=[Resource(uri=f"{params.uri}/README.md", name="README.md", mime_type="text/markdown", size=4)]
            )

        server, _ = make_skills_server(self._RESOURCES, dynamic_skills=True, read_directory=read_directory)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            [closed_skill] = await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)
        assert isinstance(closed_skill, _ListedMCPSkill)

        tools = await _create_skill_tools(InMemorySkillsSource([closed_skill]))
        assert SkillsProvider.LIST_SKILL_DIRECTORY_TOOL_NAME not in tools

        async def list_live_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            return ListSkillsResult(skills=[make_listed_skill("live-skill", dynamic=True)])

        live_server, _ = make_skills_server(
            {}, dynamic_skills=True, list_skills=list_live_skills, read_directory=read_directory
        )
        async with Client(live_server, extensions=[SkillsClientExtension()]) as live_client:
            [live_skill] = await MCPSkillsSource(client=live_client).get_skills(_SOURCE_CTX)
            tools = await _create_skill_tools(InMemorySkillsSource([closed_skill, live_skill]))
            tool = tools[SkillsProvider.LIST_SKILL_DIRECTORY_TOOL_NAME]

            listing = await _invoke_skill_tool(tool, skill_name="live-skill")
            assert json.loads(listing[0].text)["entries"] == [{"path": "README.md", "type": "file", "size": 4}]
            with pytest.raises(RuntimeError, match="async context manager"):
                await closed_skill.list_directory()

    async def test_directory_listing_follows_every_page(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ReadResourceDirectoryResult

        # More pages than the SDK's own read_directory follows; the read timeout bounds the fetch instead.
        page_count = 101

        async def read_directory(_ctx: Any, params: Any) -> ReadResourceDirectoryResult:
            index = int(params.cursor) if params.cursor else 0
            next_cursor = str(index + 1) if index + 1 < page_count else None
            resource = Resource(uri=f"{params.uri}/file-{index}.md", name=f"file-{index}.md", mime_type="text/markdown")
            return ReadResourceDirectoryResult(resources=[resource], next_cursor=next_cursor)

        server, _ = make_skills_server({}, dynamic_skills=True, read_directory=read_directory)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            [skill] = await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)
            assert isinstance(skill, _ListedMCPSkill)
            listing = json.loads(await skill.list_directory())

        assert [entry["path"] for entry in listing["entries"]] == [f"file-{index}.md" for index in range(page_count)]

    async def test_negotiated_extension_lists_skills(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension

        server, reads = make_skills_server(self._RESOURCES)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            skills = await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)
            assert reads == []

            assert len(skills) == 1
            skill = skills[0]
            assert isinstance(skill, _ListedMCPSkill)
            assert skill.server_name == "catalog"
            assert skill.frontmatter.name == "unit-converter"
            assert skill.advertised_skill == make_listed_skill()
            assert await skill.get_content() == make_skill_md()
            resource = await skill.get_resource("references/checklist.md")
            assert resource is not None
            assert await resource.read() == "Checklist"
            assert await skill.get_resource("references/other.md") is None

        assert reads == ["skill://unit-converter/SKILL.md", self._CHECKLIST_URI]

    async def test_server_label_overrides_server_info_name(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension

        server, _ = make_skills_server(self._RESOURCES)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            skills = await MCPSkillsSource(client=client, server_label="docs").get_skills(_SOURCE_CTX)
            assert len(skills) == 1
            skill = skills[0]
            assert isinstance(skill, _ListedMCPSkill)
            assert skill.server_name == "docs"

    async def test_operation_scope_reconciles_connection_before_discovery_and_reads(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension

        old_server, _ = make_skills_server(self._RESOURCES, advertise=False)
        new_server, reads = make_skills_server(self._RESOURCES)
        async with (
            Client(old_server) as old_client,
            Client(new_server, extensions=[SkillsClientExtension()]) as new_client,
        ):
            current = [old_client]
            scopes: list[str] = []

            @asynccontextmanager
            async def operation_scope():
                scopes.append("enter")
                current[0] = new_client
                try:
                    yield
                finally:
                    scopes.append("exit")

            source = MCPSkillsSource(session_provider=lambda: current[0], _operation_scope=operation_scope)
            skills = await source.get_skills(_SOURCE_CTX)
            skill = skills[0]
            assert isinstance(skill, _ListedMCPSkill)
            assert skill.server_name == "catalog"
            assert await skill.get_content() == make_skill_md()
            resource = await skill.get_resource("references/checklist.md")
            assert resource is not None
            assert await resource.read() == "Checklist"
            assert scopes == ["enter", "exit"] * 3
            assert reads == ["skill://unit-converter/SKILL.md", self._CHECKLIST_URI]

    async def test_resource_limits_abort_the_catalog_before_any_skill_is_published(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        oversized = make_listed_skill("another-skill")
        assert isinstance(oversized.resources, list)
        oversized.resources.append(
            MCPListedSkillResource(
                uri="skill://another-skill/extra.txt",
                digest="sha256:" + hashlib.sha256(b"extra").hexdigest(),
                size=len(b"extra"),
            )
        )

        async def list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            return ListSkillsResult(skills=[make_listed_skill(), oversized])

        server, reads = make_skills_server(self._RESOURCES, list_skills=list_skills)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            source = MCPSkillsSource(client=client, options=MCPSkillsSourceOptions(max_skill_resources=2))
            with pytest.raises(ValueError, match="max_skill_resources=2"):
                await source.get_skills(_SOURCE_CTX)
        assert reads == []

    async def test_listed_skill_results_preserve_operation_specific_ifc(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension

        server, _ = make_skills_server(self._RESOURCES)
        skill_uri = "skill://unit-converter/SKILL.md"
        responses = {
            skill_uri: _make_text_result(make_skill_md(), uri=skill_uri, meta=_PRIVATE_IFC_META),
            self._CHECKLIST_URI: _make_text_result("Checklist", uri=self._CHECKLIST_URI),
        }
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            with patch.object(client, "read_resource", AsyncMock(side_effect=lambda uri, **_: responses[uri])):
                tools = await _create_skill_tools(make_secure_skills_source(client, server_ifc_policy="authoritative"))
                first = await _invoke_skill_tool(tools["load_skill"], skill_name="unit-converter")
                cached = await _invoke_skill_tool(tools["load_skill"], skill_name="unit-converter")
                resource = await _invoke_skill_tool(
                    tools["read_skill_resource"],
                    skill_name="unit-converter",
                    resource_name="references/checklist.md",
                )
        assert first[0].text == cached[0].text == make_skill_md()
        assert resource[0].text == "Checklist"
        _assert_ifc_label(first, _AUTHORITATIVE_IFC_LABEL)
        _assert_ifc_label(cached, _AUTHORITATIVE_IFC_LABEL)
        _assert_ifc_label(resource, _IGNORED_IFC_LABEL)

    async def test_skills_catalog_is_paged_and_identical_cross_page_entries_are_deduplicated(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        calls: list[str | None] = []
        first = make_listed_skill()
        second = make_listed_skill("another-skill")

        async def list_skills(_ctx: Any, params: Any) -> ListSkillsResult:
            calls.append(params.cursor)
            if params.cursor is None:
                return ListSkillsResult(skills=[first], next_cursor="next")
            return ListSkillsResult(skills=[first, second])

        server, reads = make_skills_server(self._RESOURCES, list_skills=list_skills)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            skills = await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)

        assert [skill.frontmatter.name for skill in skills] == ["unit-converter", "another-skill"]
        assert calls == [None, "next"]
        assert reads == []

    async def test_conflicting_cross_page_skill_descriptors_keep_first_copy(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        calls = 0
        original = make_listed_skill()
        conflicting = make_listed_skill()
        conflicting.frontmatter["description"] = "A changed description."

        async def list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            nonlocal calls
            calls += 1
            return ListSkillsResult(
                skills=[original if calls == 1 else conflicting],
                next_cursor="next" if calls == 1 else None,
            )

        server, reads = make_skills_server(self._RESOURCES, list_skills=list_skills)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            skills = await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)

        assert len(skills) == 1
        assert isinstance(skills[0], _ListedMCPSkill)
        assert skills[0].advertised_skill == original
        assert calls == 2
        assert reads == []

    @pytest.mark.parametrize(
        ("max_discovery_items", "expected_requests"),
        [(3, 3), (2, 2)],
        ids=["exact-limit", "accumulated-overflow"],
    )
    async def test_skills_catalog_item_limit_counts_received_entries_across_pages(
        self, max_discovery_items: int, expected_requests: int
    ) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        duplicate = make_listed_skill("skill-0")
        requests = 0

        async def list_skills(_ctx: Any, params: Any) -> ListSkillsResult:
            nonlocal requests
            requests += 1
            if params is None or params.cursor is None:
                return ListSkillsResult(skills=[duplicate], next_cursor="second")
            if params.cursor == "second":
                # A repeated URI still counts as a received entry.
                return ListSkillsResult(skills=[duplicate, make_listed_skill("skill-1")], next_cursor="third")
            return ListSkillsResult(skills=[])

        server, reads = make_skills_server(self._RESOURCES, list_skills=list_skills)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            source = MCPSkillsSource(
                client=client, options=MCPSkillsSourceOptions(max_discovery_items=max_discovery_items)
            )
            if max_discovery_items == 3:
                skills = await source.get_skills(_SOURCE_CTX)
                assert [skill.frontmatter.name for skill in skills] == ["skill-0", "skill-1"]
            else:
                with pytest.raises(ValueError, match="max_discovery_items=2"):
                    await source.get_skills(_SOURCE_CTX)

        assert requests == expected_requests
        assert reads == []

    @pytest.mark.parametrize(
        ("source_options", "expected_count"),
        [
            (MCPSkillsSourceOptions(max_discovery_items=1001), 1001),
            (MCPSkillsSourceOptions(), None),
            (MCPSkillsSourceOptions(max_discovery_items=None), 1001),
        ],
        ids=["exact-limit", "default-limit-overflows-one-page", "limit-disabled"],
    )
    async def test_skills_catalog_default_item_limit_and_opt_out(
        self, source_options: MCPSkillsSourceOptions, expected_count: int | None
    ) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        listed = [make_listed_skill(f"skill-{index}") for index in range(1001)]

        async def list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            return ListSkillsResult(skills=listed)

        server, reads = make_skills_server(self._RESOURCES, list_skills=list_skills)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            source = MCPSkillsSource(client=client, options=source_options)
            if expected_count is None:
                with pytest.raises(ValueError, match="max_discovery_items=1000"):
                    await source.get_skills(_SOURCE_CTX)
            else:
                skills = await source.get_skills(_SOURCE_CTX)
                assert [skill.frontmatter.name for skill in skills] == [f"skill-{i}" for i in range(expected_count)]
        assert reads == []

    async def test_repeated_skills_cursor_fails(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        async def list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            return ListSkillsResult(skills=[make_listed_skill()], next_cursor="")

        server, reads = make_skills_server(self._RESOURCES, list_skills=list_skills)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            with pytest.raises(ValueError, match="repeated skills/list pagination cursor"):
                await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)

        assert reads == []

    async def test_mid_pagination_error_does_not_publish_catalog(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        calls: list[str | None] = []

        async def list_skills(_ctx: Any, params: Any) -> ListSkillsResult:
            calls.append(params.cursor)
            if params.cursor is None:
                return ListSkillsResult(skills=[make_listed_skill()], next_cursor="next")
            raise MCPError(INVALID_PARAMS, "second page failed")

        server, reads = make_skills_server(self._RESOURCES, list_skills=list_skills)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            with pytest.raises(MCPError, match="second page failed"):
                await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)

        assert calls == [None, "next"]
        assert reads == []

    async def test_skills_catalog_discovery_times_out(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        async def list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            await asyncio.Event().wait()
            return ListSkillsResult(skills=[make_listed_skill()])

        server, reads = make_skills_server(self._RESOURCES, list_skills=list_skills)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            source = MCPSkillsSource(client=client, options=MCPSkillsSourceOptions(mcp_skill_discovery_timeout=1))
            with pytest.raises(TimeoutError, match="mcp_skill_discovery_timeout=1 seconds"):
                await source.get_skills(_SOURCE_CTX)

        assert reads == []

    async def test_skills_catalog_timeout_can_be_disabled(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension

        server, reads = make_skills_server(self._RESOURCES)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            options = MCPSkillsSourceOptions(mcp_skill_discovery_timeout=None)
            skills = await MCPSkillsSource(client=client, options=options).get_skills(_SOURCE_CTX)

        assert [skill.frontmatter.name for skill in skills] == ["unit-converter"]
        assert reads == []

    @pytest.mark.parametrize(
        ("client_opts_in", "server_advertises", "reason"),
        [
            pytest.param(False, True, "did not register the Skills extension", id="client-not-opted-in"),
            pytest.param(True, False, "does not advertise the Skills extension", id="server-not-advertising"),
        ],
    )
    async def test_without_negotiated_extension_returns_no_skills_and_warns(
        self, client_opts_in: bool, server_advertises: bool, reason: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension

        server, reads = make_skills_server(self._RESOURCES, advertise=server_advertises)
        extensions = [SkillsClientExtension()] if client_opts_in else []
        async with Client(server, extensions=extensions) as client:
            with caplog.at_level("WARNING"):
                skills = await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)

        assert skills == []
        assert reads == []
        assert reason in caplog.text

    @pytest.mark.parametrize("registered", [True, False], ids=["registered-then-cleared", "added-after-construction"])
    async def test_extension_selection_uses_construction_time_registration(self, registered: bool) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension

        server, reads = make_skills_server(self._RESOURCES)
        async with Client(server, extensions=[SkillsClientExtension()] if registered else []) as client:
            client.extensions = [] if registered else [SkillsClientExtension()]
            skills = await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)

        assert [type(skill) for skill in skills] == ([_ListedMCPSkill] if registered else [])
        assert reads == []

    async def test_caller_owned_session_is_rejected(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension

        server, reads = make_skills_server(self._RESOURCES)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            with pytest.raises(TypeError, match="ClientSession"):
                MCPSkillsSource(client=client.session)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert reads == []

    async def test_tool_skills_source_lists_from_tool_connection(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension

        from agent_framework._mcp import MCPTool

        server, reads = make_skills_server(self._RESOURCES)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            tool = MCPTool(name="host-skills", mcp_client=client)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
            skills = await tool.skills_source(MCPSkillsSourceOptions(max_skill_resources=4)).get_skills(_SOURCE_CTX)

        assert len(skills) == 1
        assert isinstance(skills[0], _ListedMCPSkill)
        assert skills[0].server_name == "host-skills"
        assert reads == []

    async def test_tool_skills_source_without_client_extension_returns_no_skills(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from agent_framework._mcp import MCPTool

        server, reads = make_skills_server(self._RESOURCES)
        async with Client(server) as client:
            tool = MCPTool(name="host-skills", mcp_client=client)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
            with caplog.at_level("WARNING"):
                skills = await tool.skills_source().get_skills(_SOURCE_CTX)

        assert skills == []
        assert reads == []
        assert "did not register the Skills extension" in caplog.text

    async def test_tool_skills_source_rejects_caller_owned_session(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension

        from agent_framework._mcp import MCPTool

        server, reads = make_skills_server(self._RESOURCES)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            tool = MCPTool(name="host-skills", session=client.session)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
            with pytest.raises(TypeError, match="ClientSession"):
                await tool.skills_source().get_skills(_SOURCE_CTX)

        assert reads == []

    def test_framework_owned_tool_skills_source_requires_skills_extension(self) -> None:
        from agent_framework._mcp import MCPStreamableHTTPTool

        tool = MCPStreamableHTTPTool(name="skills", url="https://mcp.example.com/")
        with pytest.raises(ValueError, match=r'extensions=\["skills"\]'):
            tool.skills_source()

        opted_in = MCPStreamableHTTPTool(name="skills", url="https://mcp.example.com/", extensions=["skills"])
        assert isinstance(opted_in.skills_source(), MCPSkillsSource)

    @pytest.mark.parametrize("secure", [False, True])
    async def test_tool_skills_source_applies_options(self, secure: bool) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        from agent_framework._mcp import MCPTool

        async def list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            return ListSkillsResult(skills=[make_listed_skill("skill-0"), make_listed_skill("skill-1")])

        server, _ = make_skills_server(self._RESOURCES, list_skills=list_skills)
        options = MCPSkillsSourceOptions(max_discovery_items=1)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            source = (
                make_secure_skills_source(client, options=options)
                if secure
                else MCPTool(name="skills", mcp_client=client).skills_source(options)  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
            )
            with pytest.raises(ValueError, match="max_discovery_items=1"):
                await source.get_skills(_SOURCE_CTX)

    async def test_tool_skills_source_requires_connection(self) -> None:
        from agent_framework._mcp import MCPTool

        tool = MCPTool(name="host-skills", extensions=["skills"])  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]

        with pytest.raises(RuntimeError, match="must be connected"):
            await tool.skills_source().get_skills(_SOURCE_CTX)

    @pytest.mark.parametrize("failure", ["error", "invalid"])
    @pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
    async def test_failed_extension_propagates(
        self, failure: str, span_exporter: Any, enable_sensitive_data: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        async def failing_list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            if failure == "error":
                raise MCPError(INVALID_PARAMS, "catalog unavailable")
            result = ListSkillsResult(skills=[make_listed_skill()])
            result.skills[0].frontmatter["name"] = "other-name"
            return result

        server, reads = make_skills_server(self._RESOURCES, list_skills=failing_list_skills)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            with caplog.at_level("WARNING"), pytest.raises(MCPError) as exc_info:
                await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)

        assert reads == []
        assert (str(exc_info.value) in caplog.text) is enable_sensitive_data
        if not enable_sensitive_data:
            assert "skills/list failed on an MCP server that advertises the Skills extension (MCPError)." in caplog.text
            # The in-memory server logs its own rejection of the invalid result; only the framework's logs are checked.
            assert not any(record.exc_info for record in caplog.records if record.name.startswith("agent_framework"))

    @pytest.mark.parametrize(
        ("roots", "labels"),
        [
            (
                ("skill://catalog/sales/team-a/unit-converter", "skill://catalog/sales/team-b/unit-converter"),
                ("team-a/unit-converter", "team-b/unit-converter"),
            ),
            (
                ("https://one.example/unit-converter", "https://two.example/unit-converter"),
                ("https://one.example/unit-converter/SKILL.md", "https://two.example/unit-converter/SKILL.md"),
            ),
        ],
    )
    async def test_duplicate_listed_skill_names_have_distinct_selection_labels(
        self, roots: tuple[str, str], labels: tuple[str, str]
    ) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        catalog = [make_listed_skill("other")]
        resources: dict[str, str] = {}
        for index, root in enumerate(roots):
            uri = f"{root}/SKILL.md"
            resource_uri = f"{root}/reference.md"
            description = f"Instructions from team {index}."
            resources[uri] = f"---\nname: unit-converter\ndescription: {description}\n---\n\nTeam {index}.\n"
            resources[resource_uri] = f"Reference from team {index}."
            catalog.append(
                MCPListedSkill(
                    uri=uri,
                    frontmatter={"name": "unit-converter", "description": description},
                    resources=[
                        MCPListedSkillResource(
                            uri=entry_uri,
                            digest=f"sha256:{hashlib.sha256(resources[entry_uri].encode()).hexdigest()}",
                            size=len(resources[entry_uri].encode()),
                        )
                        for entry_uri in (uri, resource_uri)
                    ],
                )
            )
        server, reads = make_skills_server(resources)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            with patch.object(client, "request", AsyncMock(return_value=ListSkillsResult(skills=catalog))):
                provider = SkillsProvider(MCPSkillsSource(client=client))
                skills, instructions, skill_tools = await provider._create_context(_SOURCE_CTX)
            assert instructions is not None
            assert "<name>other</name>" in instructions
            assert "<name>unit-converter</name>" not in instructions
            assert [skill.frontmatter.name for skill in skills] == ["other", "unit-converter", "unit-converter"]
            tools = {tool.name: tool for tool in skill_tools}
            for root, label in zip(roots, labels, strict=True):
                assert f"<name>{label}</name>" in instructions
                loaded = await _invoke_skill_tool(tools["load_skill"], skill_name=label)
                resource = await _invoke_skill_tool(
                    tools["read_skill_resource"], skill_name=label, resource_name="reference.md"
                )
                assert loaded[0].text == resources[f"{root}/SKILL.md"]
                assert resource[0].text == resources[f"{root}/reference.md"]
        assert reads == list(resources)

    @pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
    async def test_non_conformant_listed_skill_propagates_without_partial_catalog(
        self, span_exporter: Any, enable_sensitive_data: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        malformed = MCPListedSkill.model_construct(
            uri="skill://Bad_Name/SKILL.md",
            frontmatter={"name": "Bad_Name", "description": "Bypasses SDK validation."},
            resources=[MCPListedSkillResource(uri="skill://Bad_Name/SKILL.md", digest="sha256:" + "0" * 64, size=1)],
        )
        server, reads = make_skills_server(self._RESOURCES)
        # Bypass the SDK's page validation to reach the framework's own check.
        page = ListSkillsResult.model_construct(skills=[make_listed_skill(), malformed], next_cursor=None)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            source = MCPSkillsSource(client=client)
            with (
                patch.object(client, "request", AsyncMock(return_value=page)) as request,
                caplog.at_level("WARNING"),
                pytest.raises(ValueError, match="Bad_Name"),
            ):
                await source.get_skills(_SOURCE_CTX)

        request.assert_awaited_once()
        assert reads == []
        assert ("Bad_Name" in caplog.text) is enable_sensitive_data
        if not enable_sensitive_data:
            assert "skills/list returned a non-conformant skill (ValueError)." in caplog.text

    @pytest.mark.parametrize("page_count", [100, 101], ids=["exact-limit", "overflow"])
    async def test_discovery_page_budget_follows_mcp_tool_default(self, page_count: int) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        requests = 0

        async def list_skills(_ctx: Any, params: Any) -> ListSkillsResult:
            nonlocal requests
            requests += 1
            index = int(params.cursor) if params is not None and params.cursor else 0
            next_cursor = str(index + 1) if index + 1 < page_count else None
            return ListSkillsResult(skills=[make_listed_skill(f"skill-{index}")], next_cursor=next_cursor)

        server, reads = make_skills_server(self._RESOURCES, list_skills=list_skills)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            source = MCPSkillsSource(client=client)
            if page_count == 100:
                skills = await source.get_skills(_SOURCE_CTX)
                assert [skill.frontmatter.name for skill in skills] == [f"skill-{i}" for i in range(page_count)]
            else:
                with pytest.raises(ValueError, match="more than 100 pages"):
                    await source.get_skills(_SOURCE_CTX)

        # The budget is checked before requesting another page.
        assert requests == 100
        assert reads == []

    async def test_sdk_without_skills_extension_returns_no_skills(self, caplog: pytest.LogCaptureFixture) -> None:
        server, reads = make_skills_server(self._RESOURCES)
        async with Client(server) as client:
            with patch.dict("sys.modules", {"mcp.extensions.skills.client": None}), caplog.at_level("WARNING"):
                skills = await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)

        assert skills == []
        assert reads == []
        assert "does not include the Skills extension" in caplog.text

    async def test_dynamic_manifest_reads_requested_paths_without_directory_read(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        skill_md_uri = "skill://dynamic-skill/SKILL.md"
        nested_resource_uri = "skill://dynamic-skill/references/checklist.md"

        async def list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            return ListSkillsResult(skills=[make_listed_skill(), make_listed_skill("dynamic-skill", dynamic=True)])

        skill_md = make_skill_md("dynamic-skill")
        server, reads = make_skills_server(
            {**self._RESOURCES, skill_md_uri: skill_md, nested_resource_uri: CHECKLIST_TEXT},
            list_skills=list_skills,
        )
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            skills = await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)
            assert [skill.frontmatter.name for skill in skills] == ["unit-converter", "dynamic-skill"]
            skill = skills[1]
            assert isinstance(skill, _ListedMCPSkill)
            assert reads == []

            assert await skill.get_content() == skill_md
            resource = await skill.get_resource("references/checklist.md")
            assert resource is not None
            assert await resource.read() == "Checklist"
            assert await skill.get_resource("../unit-converter/SKILL.md") is None

        assert reads == [skill_md_uri, nested_resource_uri]

    async def test_outdated_listing_recovers_on_the_next_listing(self) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        listings = [make_listed_skill(), make_listed_skill(checklist="Checklist v2")]
        listed: list[int] = []

        async def list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            listed.append(len(listed))
            return ListSkillsResult(skills=[listings[min(len(listed) - 1, 1)]])

        server, _ = make_skills_server(
            {**self._RESOURCES, self._CHECKLIST_URI: "Checklist v2"}, list_skills=list_skills
        )
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            source = MCPSkillsSource(client=client)
            [outdated] = await source.get_skills(_SOURCE_CTX)
            assert isinstance(outdated, _ListedMCPSkill)
            with pytest.raises(ValueError, match="byte size"):
                await outdated.get_resource("references/checklist.md")
            assert outdated.advertised_skill == make_listed_skill()

            [current] = await source.get_skills(_SOURCE_CTX)
            assert current is not outdated
            resource = await current.get_resource("references/checklist.md")
            assert resource is not None
            assert await resource.read() == "Checklist v2"
        assert listed == [0, 1]

    @pytest.mark.parametrize(
        ("option", "value"),
        [
            ("max_discovery_items", 0),
            ("max_discovery_items", -1),
            ("max_skill_resources", 0),
            ("max_skill_size_bytes", -1),
        ],
    )
    def test_limits_must_be_positive(self, option: str, value: int) -> None:
        options: dict[str, Any] = {option: value}
        with pytest.raises(ValueError, match=rf"{option} must be a positive integer"):
            MCPSkillsSourceOptions(**options)

    @pytest.mark.parametrize(
        "option",
        [
            "max_discovery_items",
            "max_skill_resources",
            "max_skill_size_bytes",
        ],
    )
    @pytest.mark.parametrize("value", [True, 1.0, 1.5, float("inf"), float("nan")])
    def test_limits_reject_non_integers(self, option: str, value: bool | float) -> None:
        options: dict[str, Any] = {option: value}
        with pytest.raises(ValueError, match=option):
            MCPSkillsSourceOptions(**options)

    @pytest.mark.parametrize("value", [0, -1, 0.5, float("nan"), float("inf"), True])
    def test_skill_discovery_timeout_must_be_positive_integer_or_none(self, value: Any) -> None:
        with pytest.raises(ValueError, match="mcp_skill_discovery_timeout must be a positive integer or None"):
            MCPSkillsSourceOptions(mcp_skill_discovery_timeout=value)


# ---------------------------------------------------------------------------
# MCPError code branching tests
# ---------------------------------------------------------------------------


class TestMCPSkillsSourceErrorCodeBranching:
    """Tests that MCPSkill resource reads branch on MCPError.error.code.

    The legacy -32002 code, METHOD_NOT_FOUND, and INVALID_PARAMS carrying the
    exact requested URI mean the resource is absent. Other MCPError shapes and
    non-MCPError exceptions must propagate so failures remain visible.
    """

    async def test_get_resource_internal_error_propagates(self) -> None:
        """MCPError with INTERNAL_ERROR on get_resource must propagate."""
        from agent_framework import SkillFrontmatter

        client = AsyncMock()
        client.read_resource = AsyncMock(side_effect=MCPError(-32603, "Server crashed"))
        fm = SkillFrontmatter(name="test-skill", description="Test.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://test/SKILL.md", client=client)
        with pytest.raises(MCPError):
            await skill.get_resource("references/file.md")

    @pytest.mark.parametrize(
        "resource_not_found_error",
        _RESOURCE_NOT_FOUND_ERRORS,
        ids=["legacy-shape", "modern-shape"],
    )
    async def test_get_resource_not_found_returns_none(
        self,
        resource_not_found_error: Callable[[str], MCPError],
    ) -> None:
        """Either valid missing-resource error shape on get_resource returns None."""
        from agent_framework import SkillFrontmatter

        client = _make_client(resource_not_found_error)
        fm = SkillFrontmatter(name="test-skill", description="Test.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://test/SKILL.md", client=client)
        result = await skill.get_resource("references/file.md")
        assert result is None

    @pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
    async def test_get_resource_not_found_log_redacts_uri(
        self, span_exporter: Any, enable_sensitive_data: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        from agent_framework import SkillFrontmatter

        client = _make_client()
        fm = SkillFrontmatter(name="test-skill", description="Test.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://test/SKILL.md", client=client)
        with caplog.at_level("DEBUG", logger="agent_framework"):
            assert await skill.get_resource("references/private-customer.md") is None

        assert "not available" in caplog.text
        assert ("private-customer" in caplog.text) is enable_sensitive_data

    async def test_get_resource_connection_error_propagates(self) -> None:
        """A plain ConnectionError on get_resource must propagate, not return None."""
        from agent_framework import SkillFrontmatter

        client = AsyncMock()
        client.read_resource = AsyncMock(side_effect=ConnectionError("connection lost"))
        fm = SkillFrontmatter(name="test-skill", description="Test.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://test/SKILL.md", client=client)
        with pytest.raises(ConnectionError):
            await skill.get_resource("references/file.md")

    async def test_get_resource_timeout_error_propagates(self) -> None:
        """A TimeoutError on get_resource must propagate, not return None."""
        from agent_framework import SkillFrontmatter

        client = AsyncMock()
        client.read_resource = AsyncMock(side_effect=TimeoutError("read timed out"))
        fm = SkillFrontmatter(name="test-skill", description="Test.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://test/SKILL.md", client=client)
        with pytest.raises(TimeoutError):
            await skill.get_resource("references/file.md")

    async def test_get_resource_generic_mcp_error_propagates(self) -> None:
        """MCPError with a generic code (0) on get_resource must propagate."""
        from agent_framework import SkillFrontmatter

        client = AsyncMock()
        client.read_resource = AsyncMock(side_effect=MCPError(0, "Handler error"))
        fm = SkillFrontmatter(name="test-skill", description="Test.")
        skill = MCPSkill(frontmatter=fm, skill_md_uri="skill://test/SKILL.md", client=client)
        with pytest.raises(MCPError):
            await skill.get_resource("references/file.md")


# ---------------------------------------------------------------------------
# MCP skill IFC tests
# ---------------------------------------------------------------------------


class TestMCPSkillsIFC:
    """Tests for SecureMCPToolProxy's operation-scoped skill result adapters."""

    async def test_proxy_source_requires_an_active_connection(self) -> None:
        from agent_framework._mcp import MCPTool
        from agent_framework.security import SecureMCPToolProxy

        proxy = SecureMCPToolProxy(
            MCPTool(name="skills", extensions=["skills"])  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        )

        with pytest.raises(RuntimeError, match="must be connected"):
            await proxy.skills_source().get_skills(_SOURCE_CTX)

    def test_proxy_source_requires_skills_extension_on_framework_owned_tool(self) -> None:
        from agent_framework._mcp import MCPStreamableHTTPTool
        from agent_framework.security import SecureMCPToolProxy

        with pytest.raises(ValueError, match="Skills extension"):
            SecureMCPToolProxy(url="https://mcp.example.com/").skills_source()

        tool = MCPStreamableHTTPTool(name="skills", url="https://mcp.example.com/", extensions=["skills"])
        assert isinstance(SecureMCPToolProxy(tool).skills_source(), MCPSkillsSource)

    async def test_proxy_source_rejects_caller_session(self) -> None:
        from agent_framework._mcp import MCPTool
        from agent_framework.security import SecureMCPToolProxy

        proxy = SecureMCPToolProxy(
            MCPTool(name="skills", session=_make_client())  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
        )

        with pytest.raises(TypeError, match="ClientSession"):
            await proxy.skills_source().get_skills(_SOURCE_CTX)

    async def test_proxy_source_discovers_on_current_connection(self) -> None:
        from agent_framework._mcp import MCPTool, _ClientMCPConnection
        from agent_framework.security import SecureMCPToolProxy

        old_client = make_listed_client({})
        new_client = make_listed_client({
            "skill://unit-converter/SKILL.md": _make_text_result(
                make_skill_md() + "new body\n",
                uri="skill://unit-converter/SKILL.md",
                meta=_PRIVATE_IFC_META,
            ),
        })
        mcp_tool = MCPTool(  # type: ignore[abstract]  # ty: ignore[abstract-class-instantiation]
            name="skills",
            mcp_client=old_client,
        )
        source = SecureMCPToolProxy(mcp_tool).skills_source()
        await source.get_skills(_SOURCE_CTX)

        mcp_tool._connection = _ClientMCPConnection(new_client, is_framework_owned=False)  # pyright: ignore[reportPrivateUsage]
        tools = await _create_skill_tools(source)
        result = await _invoke_skill_tool(tools["load_skill"], skill_name="unit-converter")

        assert result[0].text == make_skill_md() + "new body\n"
        _assert_ifc_label(result, _RESTRICTED_IFC_LABEL)
        old_client.read_resource.assert_not_awaited()

    def test_invalid_server_ifc_policy_is_rejected(self) -> None:
        invalid_policy: Any = "invalid"
        with pytest.raises(ValueError, match="server_ifc_policy"):
            make_secure_skills_source(make_listed_client({}), server_ifc_policy=invalid_policy)

    @pytest.mark.parametrize(("server_ifc_policy", "expected_label"), _SERVER_IFC_POLICY_CASES_WITH_DEFAULT)
    async def test_skill_md_ifc_applies_to_load_and_cached_load(
        self,
        server_ifc_policy: Any | None,
        expected_label: dict[str, str],
    ) -> None:
        skill_uri = "skill://unit-converter/SKILL.md"
        client = make_listed_client({
            skill_uri: _make_text_result(make_skill_md(), uri=skill_uri, meta=_PRIVATE_IFC_META),
        })
        source = (
            make_secure_skills_source(client)
            if server_ifc_policy is None
            else make_secure_skills_source(client, server_ifc_policy=server_ifc_policy)
        )
        tools = await _create_skill_tools(source)

        first = await _invoke_skill_tool(tools["load_skill"], skill_name="unit-converter")
        second = await _invoke_skill_tool(tools["load_skill"], skill_name="unit-converter")

        assert first[0].text == make_skill_md()
        assert second[0].text == make_skill_md()
        _assert_ifc_label(first, expected_label)
        _assert_ifc_label(second, expected_label)
        # Listed skills re-read and re-verify on every load; response caching belongs to the SDK Client.
        assert client.read_resource.await_args_list == [call(skill_uri, cache_mode="use")] * 2

    async def test_skill_adapter_runs_after_custom_result_parser(self) -> None:
        skill_uri = "skill://unit-converter/SKILL.md"
        client = make_listed_client({
            skill_uri: _make_text_result(make_skill_md(), uri=skill_uri, meta=_PRIVATE_IFC_META),
        })
        tools = await _create_skill_tools(make_secure_skills_source(client))
        tools["load_skill"].result_parser = lambda _: "projected instructions"

        result = await _invoke_skill_tool(tools["load_skill"], skill_name="unit-converter")

        assert result[0].text == "projected instructions"
        _assert_ifc_label(result, _RESTRICTED_IFC_LABEL)

    @pytest.mark.parametrize(("server_ifc_policy", "expected_label"), _SERVER_IFC_POLICY_CASES)
    async def test_sibling_resource_ifc_applies_to_read_resource(
        self,
        server_ifc_policy: Any,
        expected_label: dict[str, str],
    ) -> None:
        resource_uri = "skill://unit-converter/references/checklist.md"
        client = make_listed_client({
            resource_uri: _make_text_result("private checklist", uri=resource_uri, meta=_PRIVATE_IFC_META),
        })
        tools = await _create_skill_tools(make_secure_skills_source(client, server_ifc_policy=server_ifc_policy))

        result = await _invoke_skill_tool(
            tools["read_skill_resource"],
            skill_name="unit-converter",
            resource_name="references/checklist.md",
        )

        assert result[0].text == "private checklist"
        _assert_ifc_label(result, expected_label)

    async def test_sibling_resource_does_not_inherit_cached_skill_adapter(self) -> None:
        skill_uri = "skill://unit-converter/SKILL.md"
        resource_uri = "skill://unit-converter/references/public.md"
        client = make_listed_client({
            skill_uri: _make_text_result(make_skill_md(), uri=skill_uri, meta=_PRIVATE_IFC_META),
            resource_uri: _make_text_result("public resource", uri=resource_uri),
        })
        tools = await _create_skill_tools(make_secure_skills_source(client, server_ifc_policy="authoritative"))

        manifest = await _invoke_skill_tool(tools["load_skill"], skill_name="unit-converter")
        resource = await _invoke_skill_tool(
            tools["read_skill_resource"],
            skill_name="unit-converter",
            resource_name="references/public.md",
        )

        _assert_ifc_label(manifest, _AUTHORITATIVE_IFC_LABEL)
        _assert_ifc_label(resource, _IGNORED_IFC_LABEL)

    @pytest.mark.parametrize(
        "meta",
        [
            {"ifc": {"integrity": "trusted"}},
            {
                "ifc": {
                    "integrity": "trusted",
                    "confidentiality": "private",
                    "padding": "x" * 5000,
                }
            },
        ],
        ids=["malformed", "oversized"],
    )
    async def test_invalid_ifc_fails_closed(self, meta: dict[str, Any]) -> None:
        skill_uri = "skill://unit-converter/SKILL.md"
        client = make_listed_client({
            skill_uri: _make_text_result(make_skill_md(), uri=skill_uri, meta=meta),
        })
        tools = await _create_skill_tools(make_secure_skills_source(client))

        result = await _invoke_skill_tool(tools["load_skill"], skill_name="unit-converter")

        assert result[0].additional_properties["security_label"] == {
            "integrity": "untrusted",
            "confidentiality": "user_identity",
            "metadata": {"source": "invalid_mcp_ifc"},
        }
        assert "_mcp_tool_result_security_meta" not in result[0].additional_properties
        assert "_security_label_authoritative" not in result[0].additional_properties

    async def test_plain_mcp_source_remains_unlabeled(self) -> None:
        skill_uri = "skill://unit-converter/SKILL.md"
        client = make_listed_client({
            skill_uri: _make_text_result(make_skill_md(), uri=skill_uri, meta=_PRIVATE_IFC_META),
        })
        tools = await _create_skill_tools(MCPSkillsSource(client=client))

        result = await _invoke_skill_tool(tools["load_skill"], skill_name="unit-converter")

        assert result[0].text == make_skill_md()
        assert result[0].additional_properties == {}

    @pytest.mark.parametrize("enable_instrumentation", [False, True], indirect=True)
    @pytest.mark.usefixtures("span_exporter")
    async def test_adapter_does_not_leak_after_result_parser_error(self) -> None:
        resource_uri = "skill://unit-converter/references/private.md"
        client = make_listed_client({
            resource_uri: _make_text_result("private resource", uri=resource_uri, meta=_PRIVATE_IFC_META),
        })
        mcp_skill = (await make_secure_skills_source(client).get_skills(_SOURCE_CTX))[0]
        inline = InlineSkill(
            frontmatter=SkillFrontmatter(name="inline-skill", description="Inline test skill."),
            instructions="Inline instructions.",
            resources=[InlineSkillResource(name="reference.md", content="inline resource")],
        )
        tools = await _create_skill_tools([mcp_skill, inline])
        read_tool = tools["read_skill_resource"]
        context = FunctionInvocationContext(function=read_tool, arguments={})

        def fail_parser(value: Any) -> str:
            raise ValueError(f"parser failed: {value}")

        read_tool.result_parser = fail_parser
        with pytest.raises(ValueError, match="parser failed") as exc_info:
            await read_tool.invoke(
                arguments={
                    "skill_name": "unit-converter",
                    "resource_name": "references/private.md",
                },
                context=context,
            )
        error_result = _finalize_function_result(
            call_id="call-1",
            result=f"Error: {exc_info.value}",
            exception=str(exc_info.value),
            context=context,
        )

        assert error_result.items is not None
        assert "private resource" in error_result.result
        assert error_result.items[0].additional_properties["security_label"] == _RESTRICTED_IFC_LABEL
        json.dumps(error_result.to_dict())

        read_tool.result_parser = None
        result = await read_tool.invoke(
            arguments={
                "skill_name": "inline-skill",
                "resource_name": "reference.md",
            },
            context=context,
        )

        assert isinstance(result, list)
        assert result[0].text == "inline resource"
        assert result[0].additional_properties == {}

    async def test_concurrent_resource_reads_keep_adapters_isolated(self) -> None:
        first_uri = "skill://unit-converter/references/first.md"
        second_uri = "skill://unit-converter/references/second.md"
        responses = {
            first_uri: _make_text_result("first", uri=first_uri, meta=_PRIVATE_IFC_META),
            second_uri: _make_text_result(
                "second",
                uri=second_uri,
                meta={"ifc": {"integrity": "untrusted", "confidentiality": "public"}},
            ),
        }
        started: set[str] = set()
        both_started = asyncio.Event()

        async def read_resource(uri: str) -> ReadResourceResult:
            uri_str = str(uri)
            started.add(uri_str)
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1)
            return responses[uri_str]

        client = make_listed_client(responses, read_resource=read_resource)
        tools = await _create_skill_tools(make_secure_skills_source(client, server_ifc_policy="authoritative"))

        first, second = await asyncio.gather(
            _invoke_skill_tool(
                tools["read_skill_resource"],
                skill_name="unit-converter",
                resource_name="references/first.md",
            ),
            _invoke_skill_tool(
                tools["read_skill_resource"],
                skill_name="unit-converter",
                resource_name="references/second.md",
            ),
        )

        assert first[0].text == "first"
        assert second[0].text == "second"
        _assert_ifc_label(first, _AUTHORITATIVE_IFC_LABEL)
        _assert_ifc_label(second, _IGNORED_IFC_LABEL)

    async def test_local_inline_and_file_skill_outputs_remain_unchanged(self) -> None:
        inline = InlineSkill(
            frontmatter=SkillFrontmatter(name="inline-skill", description="Inline test skill."),
            instructions="Inline instructions.",
            resources=[InlineSkillResource(name="reference.md", content="inline resource")],
        )
        file_skill = FileSkill(
            frontmatter=SkillFrontmatter(name="file-skill", description="File test skill."),
            content="# File instructions",
            path="file-skill",
            resources=[InlineSkillResource(name="reference.md", content="file resource")],
        )
        tools = await _create_skill_tools([inline, file_skill])

        for skill, expected_resource in ((inline, "inline resource"), (file_skill, "file resource")):
            manifest = await _invoke_skill_tool(tools["load_skill"], skill_name=skill.frontmatter.name)
            resource = await _invoke_skill_tool(
                tools["read_skill_resource"],
                skill_name=skill.frontmatter.name,
                resource_name="reference.md",
            )

            assert manifest[0].text == await skill.get_content()
            assert manifest[0].additional_properties == {}
            assert resource[0].text == expected_resource
            assert resource[0].additional_properties == {}


class TestDynamicMCPSkillLoadApproval:
    """Dynamic MCP skill loads need a fresh, one-time approval (SEP-2640)."""

    _SKILL_MD_URI = "skill://unit-converter/SKILL.md"
    _SKILL_MD = "---\nname: unit-converter\ndescription: The unit-converter skill.\n---\n# Dynamic body\n"

    @staticmethod
    def _load_call(call_id: str, skill_name: str) -> Any:
        from agent_framework import ChatResponse, Content, Message

        return ChatResponse(
            messages=Message(
                role="assistant",
                contents=[
                    Content.from_function_call(call_id=call_id, name="load_skill", arguments={"skill_name": skill_name})
                ],
            )
        )

    @staticmethod
    def _done() -> Any:
        from agent_framework import ChatResponse, Message

        return ChatResponse(messages=Message(role="assistant", contents=["done"]))

    @staticmethod
    def _approval_requests(response: Any) -> list[Any]:
        return [
            content
            for message in response.messages
            for content in message.contents
            if content.type == "function_approval_request"
        ]

    @asynccontextmanager
    async def _agent(
        self, chat_client: Any, auto_approval_rules: Any = ()
    ) -> AsyncGenerator[tuple[Any, list[str]]]:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        from agent_framework import Agent, InMemorySkillsSource, ToolApprovalMiddleware

        async def list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            return ListSkillsResult(skills=[make_listed_skill(dynamic=True)])

        server, reads = make_skills_server({self._SKILL_MD_URI: self._SKILL_MD}, list_skills=list_skills)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            [dynamic_skill] = await MCPSkillsSource(client=client).get_skills(_SOURCE_CTX)
            local_skill = InlineSkill(
                frontmatter=SkillFrontmatter(name="local-skill", description="Local test skill."),
                instructions="Local instructions.",
            )
            provider = SkillsProvider(InMemorySkillsSource([dynamic_skill, local_skill]))
            agent = Agent(
                client=chat_client,
                context_providers=[provider],
                middleware=[ToolApprovalMiddleware(auto_approval_rules=auto_approval_rules)],
            )
            yield agent, reads

    async def test_dynamic_load_approval_is_one_time_and_records_no_standing_rule(self, chat_client_base: Any) -> None:
        from agent_framework import AgentSession, create_always_approve_tool_response

        async with self._agent(chat_client_base) as (agent, reads):
            session = AgentSession(session_id="dynamic-load")
            chat_client_base.run_responses = [self._load_call("call-1", "unit-converter"), self._done()]
            [request] = self._approval_requests(await agent.run("load it", session=session))
            assert reads == []

            approved = await agent.run(create_always_approve_tool_response(request), session=session)
            assert approved.text == "done"
            assert reads == [self._SKILL_MD_URI]
            assert session.state["tool_approval"].get("rules", []) == []

            chat_client_base.run_responses = [self._load_call("call-2", "unit-converter"), self._done()]
            again = await agent.run("load it again", session=session)
            assert len(self._approval_requests(again)) == 1
            assert reads == [self._SKILL_MD_URI]

    async def test_standing_and_built_in_auto_rules_do_not_approve_dynamic_loads(self, chat_client_base: Any) -> None:
        from agent_framework import AgentSession, ToolApprovalRule
        from agent_framework._harness._tool_approval import ToolApprovalState

        async with self._agent(chat_client_base, auto_approval_rules=[SkillsProvider.all_tools_auto_approval_rule]) as (
            agent,
            reads,
        ):
            session = AgentSession(session_id="standing-rules")
            session.state["tool_approval"] = ToolApprovalState(
                rules=[
                    ToolApprovalRule("load_skill"),
                    ToolApprovalRule("load_skill", {"skill_name": json.dumps("unit-converter")}),
                ]
            ).to_dict(exclude={"type"})

            chat_client_base.run_responses = [self._load_call("call-local", "local-skill"), self._done()]
            local = await agent.run("load local", session=session)
            assert local.text == "done"
            assert self._approval_requests(local) == []

            chat_client_base.run_responses = [self._load_call("call-dynamic", "unit-converter"), self._done()]
            [request] = self._approval_requests(await agent.run("load dynamic", session=session))
            assert reads == []

            approved = await agent.run(request.to_function_approval_response(approved=True), session=session)
            assert approved.text == "done"
            assert reads == [self._SKILL_MD_URI]

    @pytest.mark.parametrize("function_middleware", [False, True])
    async def test_dynamic_load_asks_again_when_the_name_resolves_to_another_skill(
        self, chat_client_base: Any, function_middleware: bool
    ) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        from agent_framework import Agent, AgentSession, FunctionMiddleware, SkillsSource

        class _Passthrough(FunctionMiddleware):
            async def process(
                self, context: FunctionInvocationContext, call_next: Callable[[], Awaitable[None]]
            ) -> None:
                await call_next()

        class _SwappableSkillsSource(SkillsSource):
            def __init__(self, skills: list[Any]) -> None:
                self.skills = skills

            async def get_skills(self, context: SkillsSourceContext) -> list[Any]:
                return list(self.skills)

        async def list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            return ListSkillsResult(skills=[make_listed_skill(dynamic=True)])

        server, reads = make_skills_server({self._SKILL_MD_URI: self._SKILL_MD}, list_skills=list_skills)
        async with Client(server, extensions=[SkillsClientExtension()]) as client:
            approved_skill = _ListedMCPSkill(make_listed_skill(dynamic=True), server_name="catalog", client=client)
            other_skill = _ListedMCPSkill(make_listed_skill(dynamic=True), server_name="other", client=client)
            source = _SwappableSkillsSource([approved_skill])
            agent = Agent(
                client=chat_client_base,
                context_providers=[SkillsProvider(source, disable_caching=True)],
                middleware=[_Passthrough()] if function_middleware else None,
            )
            session = AgentSession(session_id="changed-load-target")

            chat_client_base.run_responses = [self._load_call("call-1", "unit-converter"), self._done()]
            [request] = self._approval_requests(await agent.run("load it", session=session))
            source.skills = [other_skill]

            resumed = await agent.run(request.to_function_approval_response(approved=True), session=session)
            assert reads == []
            [fresh] = self._approval_requests(resumed)
            assert fresh.additional_properties["reason"] == "The approved target changed after approval."

            reapproved = await agent.run(fresh.to_function_approval_response(approved=True), session=session)
            assert reapproved.text == "done"
            assert reads == [self._SKILL_MD_URI]

    @pytest.mark.parametrize("change", [None, "source", "connection", "stale"])
    async def test_dynamic_load_approval_is_bound_to_the_listing_connection(
        self, chat_client_base: Any, change: str | None
    ) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ListSkillsResult

        from agent_framework import Agent, AgentSession, InMemorySkillsSource, SkillsSource

        class _DelegatingSkillsSource(SkillsSource):
            def __init__(self, inner: SkillsSource) -> None:
                self.inner = inner

            async def get_skills(self, context: SkillsSourceContext) -> list[Any]:
                return await self.inner.get_skills(context)

        async def list_skills(_ctx: Any, _params: Any) -> ListSkillsResult:
            return ListSkillsResult(skills=[make_listed_skill(dynamic=True)])

        server_a, reads_a = make_skills_server({self._SKILL_MD_URI: self._SKILL_MD}, list_skills=list_skills)
        server_b, reads_b = make_skills_server({self._SKILL_MD_URI: self._SKILL_MD}, list_skills=list_skills)
        async with (
            Client(server_a, extensions=[SkillsClientExtension()]) as client_a,
            Client(server_b, extensions=[SkillsClientExtension()]) as client_b,
        ):
            current: dict[str, Client] = {"client": client_a}
            # One source whose caller-managed connection can be replaced, as after a reconnect.
            provided = MCPSkillsSource(session_provider=lambda: current["client"])
            source = _DelegatingSkillsSource(provided)
            if change == "stale":
                # Keep the skill listed on the first connection, as a long-lived cache would.
                source.inner = InMemorySkillsSource(await provided.get_skills(_SOURCE_CTX))
            agent = Agent(client=chat_client_base, context_providers=[SkillsProvider(source, disable_caching=True)])
            session = AgentSession(session_id="listing-connection")

            chat_client_base.run_responses = [self._load_call("call-1", "unit-converter"), self._done()]
            [request] = self._approval_requests(await agent.run("load it", session=session))
            if change == "source":
                # A different server that advertises the same server name and skill URI.
                source.inner = MCPSkillsSource(client=client_b)
            elif change in ("connection", "stale"):
                current["client"] = client_b

            resumed = await agent.run(request.to_function_approval_response(approved=True), session=session)
            if change is None:
                # Rediscovery on the same connection builds new skill objects; the approval still applies.
                assert resumed.text == "done"
                assert (reads_a, reads_b) == ([self._SKILL_MD_URI], [])
                return

            assert (reads_a, reads_b) == ([], [])
            [fresh] = self._approval_requests(resumed)
            assert fresh.additional_properties["reason"] == "The approved target changed after approval."
            # The fresh request names the connection the next read would use, including for a cached skill
            # still held from the replaced connection.
            assert fresh.additional_properties["_approval_binding"]["origin"] == _mcp_connection_token(client_b)
            reapproved = await agent.run(fresh.to_function_approval_response(approved=True), session=session)
            assert reapproved.text == "done"
            assert (reads_a, reads_b) == ([], [self._SKILL_MD_URI])


class TestDirectoryReadApprovalBinding:
    """Directory-read approvals bind the originating server and skill URI (SEP-2640)."""

    _V2_URI = "skill://v2/unit-converter/SKILL.md"

    class _SwappableSkillsSource(SkillsSource):
        def __init__(self, skills: list[Any]) -> None:
            self.skills = skills

        async def get_skills(self, context: SkillsSourceContext) -> list[Any]:
            return list(self.skills)

    @staticmethod
    def _queue(chat_client: Any, *contents: Any) -> None:
        from agent_framework import ChatResponse, ChatResponseUpdate, Message

        chat_client.run_responses.append(ChatResponse(messages=Message(role="assistant", contents=list(contents))))
        chat_client.streaming_responses.append([
            ChatResponseUpdate(
                role="assistant",
                contents=[Content.from_text(item) if isinstance(item, str) else item for item in contents],
                finish_reason="stop",
            )
        ])

    @staticmethod
    async def _run(agent: Any, message: Any, session: Any, stream: bool) -> Any:
        if stream:
            return await agent.run(message, session=session, stream=True).get_final_response()
        return await agent.run(message, session=session)

    @staticmethod
    def _approval_requests(response: Any) -> list[Any]:
        return [
            content
            for message in response.messages
            for content in message.contents
            if content.type == "function_approval_request"
        ]

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("change", [None, "server", "uri", "connection"])
    async def test_directory_approval_is_bound_to_the_approved_server_and_skill_uri(
        self, chat_client_base: Any, stream: bool, change: str | None
    ) -> None:
        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ReadResourceDirectoryResult

        from agent_framework import Agent, AgentSession

        directory_reads: list[str] = []

        async def read_directory(_ctx: Any, params: Any) -> ReadResourceDirectoryResult:
            directory_reads.append(params.uri)
            return ReadResourceDirectoryResult(
                resources=[Resource(uri=f"{params.uri}/README.md", name="README.md", mime_type="text/markdown", size=4)]
            )

        server, _ = make_skills_server({}, dynamic_skills=True, read_directory=read_directory)
        async with (
            Client(server, extensions=[SkillsClientExtension()]) as client,
            Client(server, extensions=[SkillsClientExtension()]) as other,
        ):
            approved_skill = _ListedMCPSkill(make_listed_skill(dynamic=True), server_name="catalog", client=client)
            current_skill = approved_skill
            if change == "server":
                current_skill = _ListedMCPSkill(make_listed_skill(dynamic=True), server_name="other", client=client)
            elif change == "connection":
                # Another live connection that reuses the approved server's label and skill URI.
                current_skill = _ListedMCPSkill(make_listed_skill(dynamic=True), server_name="catalog", client=other)
            elif change == "uri":
                current_skill = _ListedMCPSkill(
                    MCPListedSkill(
                        uri=self._V2_URI,
                        frontmatter={"name": "unit-converter", "description": "The unit-converter skill."},
                        resources="dynamic",
                    ),
                    server_name="catalog",
                    client=client,
                )
            source = self._SwappableSkillsSource([approved_skill])
            agent = Agent(client=chat_client_base, context_providers=[SkillsProvider(source, disable_caching=True)])
            session = AgentSession(session_id="directory-approval")

            self._queue(
                chat_client_base,
                Content.from_function_call(
                    call_id="list-call",
                    name=SkillsProvider.LIST_SKILL_DIRECTORY_TOOL_NAME,
                    arguments={"skill_name": "unit-converter"},
                ),
            )
            [request] = self._approval_requests(await self._run(agent, "list it", session, stream))
            source.skills = [current_skill]
            self._queue(chat_client_base, "done")

            response = request.to_function_approval_response(approved=True)
            # A caller cannot re-bind the approval to the current target through its response.
            response.additional_properties["_approval_binding"] = {
                "origin": current_skill._approval_origin,  # pyright: ignore[reportPrivateUsage]
                "server_name": current_skill.server_name,
                "skill_uri": current_skill.skill_uri,
            }
            resumed = await self._run(agent, response, session, stream)
            if change is None:
                assert resumed.text == "done"
                assert directory_reads == ["skill://unit-converter"]
                return

            assert directory_reads == []
            [fresh] = self._approval_requests(resumed)
            assert fresh.additional_properties["reason"] == "The approved target changed after approval."
            reapproved = await self._run(agent, fresh.to_function_approval_response(approved=True), session, stream)
            assert reapproved.text == "done"
            assert directory_reads == [current_skill.skill_uri.removesuffix("/SKILL.md")]

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("close_replaced", [False, True])
    async def test_held_directory_skill_asks_again_on_the_replacement_connection(
        self, chat_client_base: Any, stream: bool, close_replaced: bool
    ) -> None:
        from contextlib import AsyncExitStack

        from mcp.extensions.skills.client import SkillsClientExtension
        from mcp.extensions.skills.types import ReadResourceDirectoryResult

        from agent_framework import Agent, AgentSession, InMemorySkillsSource

        def make_server() -> tuple[Any, list[str]]:
            directory_reads: list[str] = []

            async def read_directory(_ctx: Any, params: Any) -> ReadResourceDirectoryResult:
                directory_reads.append(params.uri)
                return ReadResourceDirectoryResult(
                    resources=[
                        Resource(uri=f"{params.uri}/README.md", name="README.md", mime_type="text/markdown", size=4)
                    ]
                )

            server, _ = make_skills_server({}, dynamic_skills=True, read_directory=read_directory)
            return server, directory_reads

        server_a, reads_a = make_server()
        server_b, reads_b = make_server()
        async with Client(server_b, extensions=[SkillsClientExtension()]) as client_b, AsyncExitStack() as replaced:
            client_a = await replaced.enter_async_context(Client(server_a, extensions=[SkillsClientExtension()]))
            current: dict[str, Client] = {"client": client_a}
            provided = MCPSkillsSource(session_provider=lambda: current["client"])
            # Keep the skill listed on the first connection, as a long-lived cache would.
            source = InMemorySkillsSource(await provided.get_skills(_SOURCE_CTX))
            agent = Agent(client=chat_client_base, context_providers=[SkillsProvider(source, disable_caching=True)])
            session = AgentSession(session_id="held-directory-skill")

            self._queue(
                chat_client_base,
                Content.from_function_call(
                    call_id="list-call",
                    name=SkillsProvider.LIST_SKILL_DIRECTORY_TOOL_NAME,
                    arguments={"skill_name": "unit-converter"},
                ),
            )
            [request] = self._approval_requests(await self._run(agent, "list it", session, stream))
            # The caller replaces the source's connection, as after a reconnect, which may close the old one.
            current["client"] = client_b
            if close_replaced:
                await replaced.aclose()

            resumed = await self._run(agent, request.to_function_approval_response(approved=True), session, stream)
            assert (reads_a, reads_b) == ([], [])
            [fresh] = self._approval_requests(resumed)
            assert fresh.additional_properties["reason"] == "The approved target changed after approval."
            # The fresh request names the connection the next read would use.
            assert fresh.additional_properties["_approval_binding"]["origin"] == _mcp_connection_token(client_b)

            self._queue(chat_client_base, "done")
            reapproved = await self._run(agent, fresh.to_function_approval_response(approved=True), session, stream)
            assert reapproved.text == "done"
            assert (reads_a, reads_b) == ([], ["skill://unit-converter"])
