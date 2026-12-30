# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import json
import unicodedata
import warnings

import pytest
import regex

from agent_framework import (
    AgentFileStore,
    AgentSession,
    Content,
    FileAccessProvider,
    FileMemoryProvider,
    FileStoreEntry,
    FunctionTool,
    InMemoryAgentFileStore,
)
from agent_framework._harness._file_memory import (
    _DESCRIPTION_DIRECTORY,
    _MAX_INDEX_ENTRIES,
    _MEMORY_INDEX_FILE_NAME,
    DEFAULT_FILE_MEMORY_INSTRUCTIONS,
    DEFAULT_FILE_MEMORY_SOURCE_ID,
    _combine_paths,
    _description_relative_path,
    _is_internal_file,
    _legacy_description_file_name,
)
from agent_framework._sessions import SessionContext

from .test_filesystem import COLLIDING_IDENTIFIERS


def _tool_by_name(tools: list[object], name: str) -> FunctionTool:
    """Return the tool with the requested name from a prepared tool list."""
    for tool in tools:
        if isinstance(tool, FunctionTool) and tool.name == name:
            return tool
    raise AssertionError(f"Tool {name!r} was not found.")


def _text(result: list[Content]) -> str:
    """Return the first content item's text (memory tools always emit text)."""
    return result[0].text or ""


async def _prepare(
    provider: FileMemoryProvider, *, session_id: str = "session-1"
) -> tuple[SessionContext, dict[str, FunctionTool]]:
    """Run ``before_run`` against a fresh session context and return tools by name."""
    session = AgentSession(session_id=session_id)
    context = SessionContext(session_id=session_id, input_messages=[])
    await provider.before_run(agent=None, session=session, context=context, state={})
    tools: dict[str, FunctionTool] = {tool.name: tool for tool in context.tools}
    return context, tools


def test_file_memory_provider_does_not_emit_deprecation_warning() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        FileMemoryProvider(store=InMemoryAgentFileStore())

    assert not [item for item in caught if issubclass(item.category, DeprecationWarning)]


def test_description_relative_path_keeps_the_whole_name_under_reserved_directory() -> None:
    """The description sidecar lives in a subdirectory and keeps the whole memory file name."""
    assert _description_relative_path("notes.md") == f"{_DESCRIPTION_DIRECTORY}/notes.md"
    assert _description_relative_path("data.json") == f"{_DESCRIPTION_DIRECTORY}/data.json"
    assert _description_relative_path("noext") == f"{_DESCRIPTION_DIRECTORY}/noext"
    # Leading-dot files keep their whole name too.
    assert _description_relative_path(".hidden") == f"{_DESCRIPTION_DIRECTORY}/.hidden"
    # The original defect: names differing only by extension must not share a sidecar.
    assert _description_relative_path("notes.md") != _description_relative_path("notes")
    assert _description_relative_path("notes.md") != _description_relative_path("notes.md.md")
    # Consecutive-dot names remain distinct.
    assert _description_relative_path("notes") != _description_relative_path("notes..md")


def test_description_directory_is_disjoint_from_memory_names_and_legacy_sidecars() -> None:
    """The sidecar directory is not an accepted ordinary memory name and cannot be a legacy sidecar.

    The directory ends in the legacy ``_description.md`` suffix (so the old
    provider rejected it as an ordinary memory write target and hid it), and a
    derived legacy sidecar always has a non-empty prefix before that suffix.
    """
    assert _DESCRIPTION_DIRECTORY.endswith("_description.md")
    assert _is_internal_file(_DESCRIPTION_DIRECTORY)
    for legacy_of in ("notes.md", "notes", "notes..md", "notes.md.md", ".hidden", "a.b.c", "x.y"):
        assert _legacy_description_file_name(legacy_of) != _DESCRIPTION_DIRECTORY
        assert _legacy_description_file_name(legacy_of) != f"{_DESCRIPTION_DIRECTORY}/x"


def test_is_internal_file_detects_sidecars_and_index() -> None:
    """Internal files are legacy sidecars and the memory index, case-insensitively."""
    assert _is_internal_file("notes_description.md")
    assert _is_internal_file("NOTES_DESCRIPTION.MD")
    assert _is_internal_file(_MEMORY_INDEX_FILE_NAME)
    assert _is_internal_file("Memories.md")
    assert not _is_internal_file("notes.md")
    assert not _is_internal_file("description.md")
    # Files using the old proposed new-format suffix were ordinary memories
    # before this change and must stay visible and writable.
    assert not _is_internal_file("notes.md.memory-description.md")
    assert not _is_internal_file("NOTES.MD.MEMORY-DESCRIPTION.MD")


def test_combine_paths_joins_with_forward_slash() -> None:
    """Working-folder paths join with a single forward slash and tolerate empties."""
    assert _combine_paths("session-1", "notes.md") == "session-1/notes.md"
    assert _combine_paths("session-1/", "/notes.md") == "session-1/notes.md"
    assert _combine_paths("", "notes.md") == "notes.md"
    assert _combine_paths("session-1", "") == "session-1"


async def test_provider_registers_tools_and_instructions() -> None:
    """``before_run`` should register all tools and the default instructions."""
    provider = FileMemoryProvider(store=InMemoryAgentFileStore())
    context, tools = await _prepare(provider)

    expected = {
        "file_memory_write",
        "file_memory_read",
        "file_memory_delete",
        "file_memory_ls",
        "file_memory_grep",
        "file_memory_replace",
        "file_memory_replace_lines",
    }
    assert set(tools) >= expected
    assert all(t.approval_mode == "never_require" for t in context.tools)  # type: ignore[attr-defined]
    assert any(DEFAULT_FILE_MEMORY_INSTRUCTIONS in chunk for chunk in context.instructions)


async def test_provider_uses_default_source_id() -> None:
    """The default source id should match the public constant."""
    provider = FileMemoryProvider(store=InMemoryAgentFileStore())
    assert provider.source_id == DEFAULT_FILE_MEMORY_SOURCE_ID


async def test_save_read_delete_round_trip() -> None:
    """The tools should drive a save/read/list/delete flow with index maintenance."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store)
    _, tools = await _prepare(provider)

    save = tools["file_memory_write"]
    read = tools["file_memory_read"]
    delete = tools["file_memory_delete"]
    list_files = tools["file_memory_ls"]

    saved = await save.invoke(arguments={"file_name": "plan.md", "content": "step 1"})
    assert "plan.md" in _text(saved) and "written" in _text(saved)

    read_back = await read.invoke(arguments={"file_name": "plan.md"})
    assert _text(read_back) == "step 1"

    # Overwrite is allowed (no overwrite flag needed).
    await save.invoke(arguments={"file_name": "plan.md", "content": "step 2"})
    assert _text(await read.invoke(arguments={"file_name": "plan.md"})) == "step 2"

    listed = json.loads(_text(await list_files.invoke()))
    assert listed == [{"name": "plan.md", "type": "file", "description": None}]

    deleted = await delete.invoke(arguments={"file_name": "plan.md"})
    assert "deleted" in _text(deleted)
    missing = await read.invoke(arguments={"file_name": "plan.md"})
    assert "not found" in _text(missing)
    missing_delete = await delete.invoke(arguments={"file_name": "plan.md"})
    assert "not found" in _text(missing_delete)


async def test_description_sidecar_is_written_and_listed() -> None:
    """Saving with a description writes a sidecar and surfaces it in listings."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)
    save = tools["file_memory_write"]
    list_files = tools["file_memory_ls"]

    result = await save.invoke(
        arguments={"file_name": "arch.md", "content": "big content", "description": "system architecture"}
    )
    assert "with description" in _text(result)

    sidecar = await store.read(_combine_paths("user-1", _description_relative_path("arch.md")))
    assert sidecar == "system architecture"

    listed = json.loads(_text(await list_files.invoke()))
    assert listed == [{"name": "arch.md", "type": "file", "description": "system architecture"}]

    # Re-saving without a description removes the sidecar.
    await save.invoke(arguments={"file_name": "arch.md", "content": "big content"})
    assert await store.read(_combine_paths("user-1", _description_relative_path("arch.md"))) is None
    listed_again = json.loads(_text(await list_files.invoke()))
    assert listed_again == [{"name": "arch.md", "type": "file", "description": None}]


async def test_delete_removes_sidecar() -> None:
    """Deleting a file also removes its companion description sidecar."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)

    await tools["file_memory_write"].invoke(arguments={"file_name": "arch.md", "content": "x", "description": "desc"})
    assert await store.read(_combine_paths("user-1", _description_relative_path("arch.md"))) == "desc"

    await tools["file_memory_delete"].invoke(arguments={"file_name": "arch.md"})
    assert await store.read(_combine_paths("user-1", _description_relative_path("arch.md"))) is None


async def test_index_is_rebuilt_and_injected_on_next_run() -> None:
    """Saved memories should be summarized in the index and injected as a context message."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)

    await tools["file_memory_write"].invoke(
        arguments={"file_name": "arch.md", "content": "x", "description": "architecture"}
    )
    await tools["file_memory_write"].invoke(arguments={"file_name": "todo.md", "content": "y"})

    index = await store.read(_combine_paths("user-1", _MEMORY_INDEX_FILE_NAME))
    assert index is not None
    assert "# Memory Index" in index
    assert "- **arch.md**: architecture" in index
    assert "- **todo.md**" in index

    # A subsequent run injects the index as a user context message.
    session = AgentSession(session_id="ignored")
    context = SessionContext(session_id="ignored", input_messages=[])
    await provider.before_run(agent=None, session=session, context=context, state={})
    injected = context.context_messages.get(DEFAULT_FILE_MEMORY_SOURCE_ID, [])
    assert len(injected) == 1
    assert injected[0].role == "user"
    assert "arch.md" in injected[0].text


async def test_list_and_search_hide_internal_files() -> None:
    """Listing and search must hide description sidecars and the memory index."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)

    await tools["file_memory_write"].invoke(
        arguments={"file_name": "arch.md", "content": "architecture text", "description": "architecture"}
    )

    listed = json.loads(_text(await tools["file_memory_ls"].invoke()))
    assert [e["name"] for e in listed] == ["arch.md"]

    # The description text lives in an internal sidecar, so a regex matching it
    # must not return the sidecar (only the memory file itself).
    found = json.loads(_text(await tools["file_memory_grep"].invoke(arguments={"regex_pattern": "architecture"})))
    names = [e["file_name"] for e in found]
    assert "arch.md" in names
    assert all(not _is_internal_file(name) for name in names)


async def test_scope_isolates_memories_across_sessions() -> None:
    """Two sessions sharing a store should not see each other's memories by default."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store)

    _, tools_a = await _prepare(provider, session_id="session-a")
    await tools_a["file_memory_write"].invoke(arguments={"file_name": "a.md", "content": "from a"})

    _, tools_b = await _prepare(provider, session_id="session-b")
    listed_b = json.loads(_text(await tools_b["file_memory_ls"].invoke()))
    assert listed_b == []

    # The original session still sees its own memory.
    _, tools_a2 = await _prepare(provider, session_id="session-a")
    listed_a = json.loads(_text(await tools_a2["file_memory_ls"].invoke()))
    assert [e["name"] for e in listed_a] == ["a.md"]


async def test_explicit_scope_shares_memories_across_sessions() -> None:
    """An explicit scope groups memories regardless of session id."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="shared")

    _, tools_a = await _prepare(provider, session_id="session-a")
    await tools_a["file_memory_write"].invoke(arguments={"file_name": "shared.md", "content": "v"})

    _, tools_b = await _prepare(provider, session_id="session-b")
    listed_b = json.loads(_text(await tools_b["file_memory_ls"].invoke()))
    assert [e["name"] for e in listed_b] == ["shared.md"]


async def test_save_rejects_reserved_internal_names() -> None:
    """Saving a file whose name collides with an internal file must be rejected."""
    provider = FileMemoryProvider(store=InMemoryAgentFileStore())
    _, tools = await _prepare(provider)
    save = tools["file_memory_write"]

    reserved = await save.invoke(arguments={"file_name": _MEMORY_INDEX_FILE_NAME, "content": "x"})
    assert "reserved" in _text(reserved)

    sidecar = await save.invoke(arguments={"file_name": "notes_description.md", "content": "x"})
    assert "reserved" in _text(sidecar)


async def test_tools_surface_path_validation_errors() -> None:
    """Path traversal and rooted paths should be reported as tool messages, not raised."""
    provider = FileMemoryProvider(store=InMemoryAgentFileStore())
    _, tools = await _prepare(provider)

    bad_save = await tools["file_memory_write"].invoke(arguments={"file_name": "../escape.md", "content": "x"})
    assert "Could not write" in _text(bad_save)

    bad_read = await tools["file_memory_read"].invoke(arguments={"file_name": "/rooted.md"})
    assert "Could not read" in _text(bad_read)

    bad_delete = await tools["file_memory_delete"].invoke(arguments={"file_name": "../escape.md"})
    assert "Could not delete" in _text(bad_delete)


async def test_provider_accepts_custom_instructions() -> None:
    """Custom instructions override the default banner."""
    provider = FileMemoryProvider(store=InMemoryAgentFileStore(), instructions="custom memory banner")
    context, _ = await _prepare(provider)
    assert "custom memory banner" in context.instructions
    assert all(DEFAULT_FILE_MEMORY_INSTRUCTIONS not in chunk for chunk in context.instructions)


def test_file_memory_provider_is_not_experimental() -> None:
    """The provider is graduated and should no longer carry experimental metadata."""
    assert getattr(FileMemoryProvider, "__feature_stage__", None) is None
    assert getattr(FileMemoryProvider, "__feature_id__", None) is None


async def test_tools_reject_nested_paths() -> None:
    """Memory files must stay flat; nested names are rejected/undiscoverable."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store)
    _, tools = await _prepare(provider)

    saved = await tools["file_memory_write"].invoke(arguments={"file_name": "notes/plan.md", "content": "x"})
    assert "subdirectory" in _text(saved)
    # Nothing should have been written for the nested name. The session
    # directory created during before_run is the only root entry, and the
    # rejected write leaves it empty (no "notes" child).
    assert [entry.name for entry in await store.list_children("")] == ["session-1"]
    assert await store.list_children("session-1") == []

    # Backslash separators are normalized to "/" and rejected the same way.
    saved_backslash = await tools["file_memory_write"].invoke(arguments={"file_name": "notes\\plan.md", "content": "x"})
    assert "subdirectory" in _text(saved_backslash)

    # Reading/deleting a nested name reports a clean "not found" message.
    read_back = await tools["file_memory_read"].invoke(arguments={"file_name": "notes/plan.md"})
    assert "not found" in _text(read_back)
    deleted = await tools["file_memory_delete"].invoke(arguments={"file_name": "notes/plan.md"})
    assert "not found" in _text(deleted)


async def test_index_caps_entries_at_max() -> None:
    """The rebuilt ``memories.md`` index lists at most ``_MAX_INDEX_ENTRIES`` files."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)
    save = tools["file_memory_write"]

    total = _MAX_INDEX_ENTRIES + 5
    for i in range(total):
        await save.invoke(arguments={"file_name": f"memory-{i:03d}.md", "content": "x"})

    index = await store.read(_combine_paths("user-1", _MEMORY_INDEX_FILE_NAME))
    assert index is not None
    entry_lines = [line for line in index.splitlines() if line.startswith("- ")]
    assert len(entry_lines) == _MAX_INDEX_ENTRIES


async def test_tools_surface_store_value_errors() -> None:
    """``ValueError`` raised by the store is returned as a tool message, not raised."""

    class _ValueErrorStore(InMemoryAgentFileStore):
        async def write(self, path: str, content: str, *, overwrite: bool = True) -> None:
            raise ValueError("boom-write")

        async def read(self, path: str) -> str | None:
            raise ValueError("boom-read")

        async def delete(self, path: str) -> bool:
            raise ValueError("boom-delete")

    provider = FileMemoryProvider(store=_ValueErrorStore())
    _, tools = await _prepare(provider)

    saved = await tools["file_memory_write"].invoke(arguments={"file_name": "plan.md", "content": "x"})
    assert "Could not write" in _text(saved) and "boom-write" in _text(saved)

    read_back = await tools["file_memory_read"].invoke(arguments={"file_name": "plan.md"})
    assert "Could not read" in _text(read_back) and "boom-read" in _text(read_back)

    deleted = await tools["file_memory_delete"].invoke(arguments={"file_name": "plan.md"})
    assert "Could not delete" in _text(deleted) and "boom-delete" in _text(deleted)


async def test_before_run_skips_injection_when_index_unreadable() -> None:
    """A failing index read must not crash the run; injection is simply skipped."""

    class _UnreadableIndexStore(InMemoryAgentFileStore):
        async def read(self, path: str) -> str | None:
            if path.endswith(_MEMORY_INDEX_FILE_NAME):
                raise ValueError("corrupt index")
            return await super().read(path)

    store = _UnreadableIndexStore()
    # Seed an index so before_run attempts to read it.
    await store.write(_combine_paths("user-1", _MEMORY_INDEX_FILE_NAME), "# Memory Index\n")
    provider = FileMemoryProvider(store=store, scope="user-1")

    session = AgentSession(session_id="s-1")
    context = SessionContext(session_id="s-1", input_messages=[])
    # Should not raise despite the unreadable index.
    await provider.before_run(agent=None, session=session, context=context, state={})
    assert context.context_messages.get(DEFAULT_FILE_MEMORY_SOURCE_ID, []) == []


async def test_search_propagates_invalid_regex() -> None:
    """An invalid regex from the model is surfaced as a raised error so it can retry."""
    provider = FileMemoryProvider(store=InMemoryAgentFileStore())
    _, tools = await _prepare(provider)

    with pytest.raises(regex.error):
        await tools["file_memory_grep"].invoke(arguments={"regex_pattern": "[unclosed"})


async def test_memory_replace() -> None:
    """``file_memory_replace`` substitutes text and enforces match-count rules."""
    provider = FileMemoryProvider(store=InMemoryAgentFileStore())
    _, tools = await _prepare(provider)
    await tools["file_memory_write"].invoke(arguments={"file_name": "a.md", "content": "foo bar foo"})

    multi = await tools["file_memory_replace"].invoke(
        arguments={"file_name": "a.md", "old_string": "foo", "new_string": "baz"}
    )
    assert "2 times" in _text(multi)

    done = await tools["file_memory_replace"].invoke(
        arguments={"file_name": "a.md", "old_string": "foo", "new_string": "baz", "replace_all": True}
    )
    assert "2 occurrence" in _text(done)
    assert _text(await tools["file_memory_read"].invoke(arguments={"file_name": "a.md"})) == "baz bar baz"

    # Unique single occurrence with the default replace_all=False -> replaces exactly one.
    await tools["file_memory_write"].invoke(arguments={"file_name": "u.md", "content": "alpha beta gamma"})
    single = await tools["file_memory_replace"].invoke(
        arguments={"file_name": "u.md", "old_string": "beta", "new_string": "BETA"}
    )
    assert "1 occurrence" in _text(single)
    assert _text(await tools["file_memory_read"].invoke(arguments={"file_name": "u.md"})) == "alpha BETA gamma"

    # Internal files (the memories.md index and *_description.md sidecars) are reserved.
    reserved = await tools["file_memory_replace"].invoke(
        arguments={"file_name": "memories.md", "old_string": "x", "new_string": "y"}
    )
    assert "reserved for internal use" in _text(reserved)
    reserved_desc = await tools["file_memory_replace"].invoke(
        arguments={"file_name": "a_description.md", "old_string": "x", "new_string": "y"}
    )
    assert "reserved for internal use" in _text(reserved_desc)


async def test_memory_replace_lines() -> None:
    """``file_memory_replace_lines`` applies literal 1-based line edits and rejects bad input."""
    provider = FileMemoryProvider(store=InMemoryAgentFileStore())
    _, tools = await _prepare(provider)

    async def write(content: str) -> None:
        await tools["file_memory_write"].invoke(arguments={"file_name": "a.md", "content": content})

    async def current() -> str:
        return _text(await tools["file_memory_read"].invoke(arguments={"file_name": "a.md"}))

    # Literal replacement: the caller supplies the trailing newline.
    await write("one\ntwo\nthree")
    done = await tools["file_memory_replace_lines"].invoke(
        arguments={"file_name": "a.md", "edits": [{"line_number": 2, "new_line": "TWO\n"}]}
    )
    assert "1 line" in _text(done)
    assert await current() == "one\nTWO\nthree"

    # Empty new_line deletes a line; embedded newlines expand one line into several.
    await write("a\nb\nc\n")
    await tools["file_memory_replace_lines"].invoke(
        arguments={
            "file_name": "a.md",
            "edits": [{"line_number": 1, "new_line": ""}, {"line_number": 2, "new_line": "b1\nb2\n"}],
        }
    )
    assert await current() == "b1\nb2\nc\n"

    oor = await tools["file_memory_replace_lines"].invoke(
        arguments={"file_name": "a.md", "edits": [{"line_number": 9, "new_line": "x"}]}
    )
    assert "out of range" in _text(oor)

    # Internal files (the memories.md index and *_description.md sidecars) are reserved.
    reserved = await tools["file_memory_replace_lines"].invoke(
        arguments={"file_name": "memories.md", "edits": [{"line_number": 1, "new_line": "x"}]}
    )
    assert "reserved for internal use" in _text(reserved)

    # Empty edits list -> failure surfaced to the caller.
    await write("one\ntwo")
    empty = await tools["file_memory_replace_lines"].invoke(arguments={"file_name": "a.md", "edits": []})
    assert "At least one line edit" in _text(empty)

    # Duplicate line numbers -> failure surfaced to the caller.
    dup = await tools["file_memory_replace_lines"].invoke(
        arguments={
            "file_name": "a.md",
            "edits": [{"line_number": 1, "new_line": "x"}, {"line_number": 1, "new_line": "y"}],
        }
    )
    assert "Duplicate" in _text(dup)


async def test_providers_sharing_a_store_keep_concurrent_edits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two providers on one store and session must not interleave edits of one memory file.

    Each provider used to hold only its own lock, so both could read the file before
    either wrote it back, and the later write dropped the other edit while both tools
    reported success.
    """
    store = InMemoryAgentFileStore()
    original_read = store.read

    async def read_then_yield(path: str) -> str | None:
        content = await original_read(path)
        await asyncio.sleep(0)  # Let the other edit run before this one writes back.
        return content

    monkeypatch.setattr(store, "read", read_then_yield)
    _, first = await _prepare(FileMemoryProvider(store=store))
    _, second = await _prepare(FileMemoryProvider(store=store))
    await first["file_memory_write"].invoke(arguments={"file_name": "notes.md", "content": "A=0\nB=0\n"})

    results = await asyncio.gather(
        first["file_memory_replace"].invoke(
            arguments={"file_name": "notes.md", "old_string": "A=0", "new_string": "A=1"}
        ),
        second["file_memory_replace_lines"].invoke(
            arguments={"file_name": "notes.md", "edits": [{"line_number": 2, "new_line": "B=1\n"}]}
        ),
    )

    assert [_text(result) for result in results] == [
        "Replaced 1 occurrence(s) in 'notes.md'.",
        "Replaced 1 line(s) in 'notes.md'.",
    ]
    assert await store.read("session-1/notes.md") == "A=1\nB=1\n"


async def test_file_access_and_memory_providers_sharing_a_store_keep_concurrent_edits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file-access provider and a memory provider on one store must not interleave edits.

    An unscoped file-access provider can edit a memory file through its store path. Its
    lock has to be the memory provider's working-folder lock, or both tools can read the
    file before either writes it back.
    """
    store = InMemoryAgentFileStore()
    original_read = store.read

    async def read_then_yield(path: str) -> str | None:
        content = await original_read(path)
        await asyncio.sleep(0)  # Let the other edit run before this one writes back.
        return content

    monkeypatch.setattr(store, "read", read_then_yield)
    _, memory_tools = await _prepare(FileMemoryProvider(store=store))
    access_context = SessionContext(session_id="session-1", input_messages=[])
    await FileAccessProvider(store=store).before_run(
        agent=None, session=AgentSession(session_id="session-1"), context=access_context, state={}
    )
    access_tools = {tool.name: tool for tool in access_context.tools}
    await memory_tools["file_memory_write"].invoke(arguments={"file_name": "notes.md", "content": "A=0\nB=0\n"})

    results = await asyncio.gather(
        memory_tools["file_memory_replace"].invoke(
            arguments={"file_name": "notes.md", "old_string": "A=0", "new_string": "A=1"}
        ),
        access_tools[FileAccessProvider.REPLACE_TOOL_NAME].invoke(
            arguments={"file_name": "session-1/notes.md", "old_string": "B=0", "new_string": "B=1"}
        ),
    )

    assert all(_text(result).startswith("Replaced 1 ") for result in results), results
    assert await store.read("session-1/notes.md") == "A=1\nB=1\n"


# region Session isolation (MSRC): the working folder derivation must be injective


async def test_colliding_session_ids_resolve_to_distinct_working_folders() -> None:
    """Session IDs that a path normalizer folds together must stay separate.

    The provider previously ran the session ID through a lossy path normalizer,
    so ``"customer-42"`` and ``"customer-42/"`` shared one working folder. An
    application that treats the session ID as part of its authorization boundary
    would then have that decision silently undone by the storage layer.
    """
    provider = FileMemoryProvider(store=InMemoryAgentFileStore())
    folders = {
        session_id: provider._resolve_working_folder(  # pyright: ignore[reportPrivateUsage]
            SessionContext(session_id=session_id, input_messages=[])
        )
        for session_id in COLLIDING_IDENTIFIERS
    }
    assert len(set(folders.values())) == len(COLLIDING_IDENTIFIERS), folders
    # Case-insensitive too: NTFS and APFS fold names that differ only in case.
    assert len({folder.lower() for folder in folders.values()}) == len(COLLIDING_IDENTIFIERS), folders


async def test_colliding_scopes_resolve_to_distinct_working_folders() -> None:
    """An explicitly configured scope gets the same injectivity guarantee."""
    folders = {
        scope: FileMemoryProvider(store=InMemoryAgentFileStore(), scope=scope)._resolve_working_folder(  # pyright: ignore[reportPrivateUsage]
            SessionContext(session_id="session-1", input_messages=[])
        )
        for scope in COLLIDING_IDENTIFIERS
    }
    assert len(set(folders.values())) == len(COLLIDING_IDENTIFIERS), folders
    assert len({folder.lower() for folder in folders.values()}) == len(COLLIDING_IDENTIFIERS), folders


async def test_safe_session_id_keeps_its_literal_working_folder() -> None:
    """Canonical IDs are unchanged, so existing stores need no migration."""
    provider = FileMemoryProvider(store=InMemoryAgentFileStore())
    folder = provider._resolve_working_folder(  # pyright: ignore[reportPrivateUsage]
        SessionContext(session_id="customer-42", input_messages=[])
    )
    assert folder == "customer-42"


async def test_working_folder_is_never_the_store_root() -> None:
    """Without a scope or session ID the provider fails closed.

    An empty working folder is the store root, from which every other scope's
    directory is visible and writable.
    """
    provider = FileMemoryProvider(store=InMemoryAgentFileStore())
    with pytest.raises(ValueError, match="requires a memory scope"):
        provider._resolve_working_folder(  # pyright: ignore[reportPrivateUsage]
            SessionContext(session_id=None, input_messages=[])
        )
    with pytest.raises(ValueError, match="requires a memory scope"):
        provider._resolve_working_folder(  # pyright: ignore[reportPrivateUsage]
            SessionContext(session_id="", input_messages=[])
        )


async def test_before_run_fails_closed_without_a_scope() -> None:
    """The failure surfaces through the public provider entry point too."""
    provider = FileMemoryProvider(store=InMemoryAgentFileStore())
    with pytest.raises(ValueError, match="requires a memory scope"):
        await provider.before_run(
            agent=None,
            session=AgentSession(session_id="ignored"),
            context=SessionContext(session_id=None, input_messages=[]),
            state={},
        )


@pytest.mark.parametrize(
    "attacker_session_id",
    ["customer-42/", "customer-42//", "customer-42\\", " customer-42 ", "customer-42/."],
)
async def test_colliding_session_cannot_read_write_or_delete_victim_memory(attacker_session_id: str) -> None:
    """End-to-end: every public memory tool stays scoped to its own session.

    Mirrors the reported attack: the victim owns ``customer-42`` and the
    attacker is authorized only for a normalization variant of it.
    """
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store)

    _, victim = await _prepare(provider, session_id="customer-42")
    await victim["file_memory_write"].invoke(
        arguments={"file_name": "secret.md", "content": "VICTIM_TOKEN=demo-secret"}
    )

    _, attacker = await _prepare(provider, session_id=attacker_session_id)

    # Discovery surfaces must not reveal the victim's memory.
    assert json.loads(_text(await attacker["file_memory_ls"].invoke())) == []
    assert json.loads(_text(await attacker["file_memory_grep"].invoke(arguments={"regex_pattern": "VICTIM"}))) == []

    # Read must not return the victim's content.
    read_result = _text(await attacker["file_memory_read"].invoke(arguments={"file_name": "secret.md"}))
    assert "demo-secret" not in read_result

    # Mutations must not reach the victim's file.
    await attacker["file_memory_write"].invoke(
        arguments={"file_name": "secret.md", "content": "ATTACKER_REPLACED_MEMORY"}
    )
    await attacker["file_memory_replace"].invoke(
        arguments={"file_name": "secret.md", "old_string": "ATTACKER", "new_string": "OVERWRITTEN"}
    )
    await attacker["file_memory_replace_lines"].invoke(
        arguments={"file_name": "secret.md", "edits": [{"line_number": 1, "new_line": "CLOBBERED\n"}]}
    )
    await attacker["file_memory_delete"].invoke(arguments={"file_name": "secret.md"})

    # The victim's memory is intact and unchanged.
    _, victim_after = await _prepare(provider, session_id="customer-42")
    assert [e["name"] for e in json.loads(_text(await victim_after["file_memory_ls"].invoke()))] == ["secret.md"]
    assert (
        _text(await victim_after["file_memory_read"].invoke(arguments={"file_name": "secret.md"}))
        == "VICTIM_TOKEN=demo-secret"
    )


async def test_multi_segment_scope_becomes_a_single_folder() -> None:
    """A scope is an opaque key, so it never expands into a nested directory."""
    provider = FileMemoryProvider(store=InMemoryAgentFileStore(), scope="tenants/alice")
    folder = provider._resolve_working_folder(  # pyright: ignore[reportPrivateUsage]
        SessionContext(session_id="session-1", input_messages=[])
    )
    assert "/" not in folder
    # ...and it must not share a folder with the sibling tenant.
    sibling = FileMemoryProvider(store=InMemoryAgentFileStore(), scope="tenants/bob")._resolve_working_folder(  # pyright: ignore[reportPrivateUsage]
        SessionContext(session_id="session-1", input_messages=[])
    )
    assert folder != sibling


# endregion


# region file-memory guards


async def _memory_tools(store: AgentFileStore) -> list[object]:
    """Prepare a FileMemoryProvider and return its registered tools."""
    provider = FileMemoryProvider(store=store, scope="scope-1")
    session = AgentSession(session_id="session-1")
    context = SessionContext(input_messages=[])
    await provider.before_run(agent=None, session=session, context=context, state={})
    return list(context.tools)


async def test_file_memory_replace_lines_honours_expected_line() -> None:
    """The write guard must work in the memory provider too, where nothing asks for approval."""
    store = InMemoryAgentFileStore()
    tools = await _memory_tools(store)
    write = _tool_by_name(tools, "file_memory_write")
    replace = _tool_by_name(tools, "file_memory_replace_lines")

    await write.invoke(arguments={"file_name": "notes.md", "content": "one\ntwo\nthree\n"})

    refused = _text(
        await replace.invoke(
            arguments={
                "file_name": "notes.md",
                "edits": [{"line_number": 3, "new_line": "X\n", "expected_line": "two"}],
            }
        )
    )
    assert "does not match the expected text" in refused

    await replace.invoke(
        arguments={
            "file_name": "notes.md",
            "edits": [{"line_number": 2, "new_line": "TWO\n", "expected_line": "two"}],
        }
    )
    assert await store.read("scope-1/notes.md") == "one\nTWO\nthree\n"


# endregion


# region description sidecar isolation (#9871)


async def test_extension_aliases_have_independent_lifecycles() -> None:
    """The #9871 repro: ``notes.md`` and ``notes`` must not share a sidecar.

    One file's description must never overwrite the other's, rewriting one
    without a description must not destroy the other's, and deleting one must
    not delete the other.
    """
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)
    save = tools["file_memory_write"]
    delete = tools["file_memory_delete"]
    read = tools["file_memory_read"]
    list_files = tools["file_memory_ls"]

    await save.invoke(arguments={"file_name": "notes.md", "content": "a", "description": "architecture"})
    await save.invoke(arguments={"file_name": "notes", "content": "b", "description": "scratch"})

    # Each file owns its own sidecar.
    assert await store.read(_combine_paths("user-1", _description_relative_path("notes.md"))) == "architecture"
    assert await store.read(_combine_paths("user-1", _description_relative_path("notes"))) == "scratch"
    listed = {e["name"]: e["description"] for e in json.loads(_text(await list_files.invoke()))}
    assert listed == {"notes.md": "architecture", "notes": "scratch"}

    # Rewriting ``notes`` without a description must not destroy ``notes.md``'s.
    await save.invoke(arguments={"file_name": "notes", "content": "b2"})
    assert await store.read(_combine_paths("user-1", _description_relative_path("notes.md"))) == "architecture"
    assert await store.read(_combine_paths("user-1", _description_relative_path("notes"))) is None

    # Deleting ``notes`` must not delete ``notes.md`` or its description.
    await delete.invoke(arguments={"file_name": "notes"})
    assert _text(await read.invoke(arguments={"file_name": "notes.md"})) == "a"
    listed = {e["name"]: e["description"] for e in json.loads(_text(await list_files.invoke()))}
    assert listed == {"notes.md": "architecture"}


async def test_extension_aliases_do_not_share_a_legacy_sidecar() -> None:
    """``notes`` and ``notes.md`` both stem to ``notes_description.md``; neither may claim it."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)
    # Both files exist up front alongside the pre-isolation sidecar they share,
    # so the sidecar is ambiguous for every subsequent operation.
    await store.write(_combine_paths("user-1", "notes.md"), "a")
    await store.write(_combine_paths("user-1", "notes"), "b")
    await store.write(_combine_paths("user-1", "notes_description.md"), "legacy")

    listed = {e["name"]: e["description"] for e in json.loads(_text(await tools["file_memory_ls"].invoke()))}
    assert listed == {"notes.md": None, "notes": None}

    # Rewriting one of them without a description must not destroy the shared
    # sidecar: it is ambiguous, so it is neither read nor deleted.
    await tools["file_memory_write"].invoke(arguments={"file_name": "notes.md", "content": "a2"})
    assert await store.read(_combine_paths("user-1", "notes_description.md")) == "legacy"


async def test_unambiguous_legacy_sidecar_is_still_read() -> None:
    """A legacy sidecar that can only belong to one file remains visible after the format change."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)
    await store.write(_combine_paths("user-1", "arch.md"), "content")
    await store.write(_combine_paths("user-1", "arch_description.md"), "legacy summary")

    listed = json.loads(_text(await tools["file_memory_ls"].invoke()))
    assert listed == [{"name": "arch.md", "type": "file", "description": "legacy summary"}]


async def test_clearing_description_clears_unambiguous_legacy_sidecar() -> None:
    """Rewriting without a description clears the legacy sidecar too, so it cannot resurface."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)
    await store.write(_combine_paths("user-1", "arch.md"), "content")
    await store.write(_combine_paths("user-1", "arch_description.md"), "legacy summary")

    await tools["file_memory_write"].invoke(arguments={"file_name": "arch.md", "content": "content2"})
    assert await store.read(_combine_paths("user-1", "arch_description.md")) is None
    listed = json.loads(_text(await tools["file_memory_ls"].invoke()))
    assert listed == [{"name": "arch.md", "type": "file", "description": None}]


async def test_sidecar_follows_the_stored_name_across_case_aliases() -> None:
    """A sidecar derives from the backend's canonical name, not the caller's spelling.

    On a case-folding store the same memory can be addressed several ways;
    deriving the sidecar from each spelling would scatter one description across
    sidecars, and a later read under a different spelling would find nothing.
    """
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)
    save = tools["file_memory_write"]
    list_files = tools["file_memory_ls"]
    delete = tools["file_memory_delete"]

    canonical = "Notes.MD"
    alias = canonical.lower()

    await save.invoke(arguments={"file_name": canonical, "content": "x", "description": "first"})
    sidecar_entries = [e.name for e in await store.list_children(_combine_paths("user-1", _DESCRIPTION_DIRECTORY))]
    assert len(sidecar_entries) == 1

    # Editing through the case alias must hit the same sidecar, not a second one.
    await save.invoke(arguments={"file_name": alias, "content": "y", "description": "second"})
    assert [
        e.name for e in await store.list_children(_combine_paths("user-1", _DESCRIPTION_DIRECTORY))
    ] == sidecar_entries

    listed = json.loads(_text(await list_files.invoke()))
    assert len(listed) == 1
    assert listed[0]["description"] == "second"
    assert (
        await store.read(
            _combine_paths("user-1", _description_relative_path(sidecar_entries[0]))
        )
        == "second"
    )

    # Deleting through the alias removes the file and its single sidecar.
    await delete.invoke(arguments={"file_name": alias})
    assert await store.list_children(_combine_paths("user-1", _DESCRIPTION_DIRECTORY)) == []
    remaining = [e.name for e in await store.list_children("user-1")]
    assert remaining == [_MEMORY_INDEX_FILE_NAME]


async def test_long_name_round_trips_through_write_list_delete() -> None:
    """A name over the byte budget still writes, lists with its description, and deletes cleanly."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)

    long_name = "c" * 240 + ".md"
    await tools["file_memory_write"].invoke(
        arguments={"file_name": long_name, "content": "body", "description": "big file"}
    )

    listed = json.loads(_text(await tools["file_memory_ls"].invoke()))
    assert listed == [{"name": long_name, "type": "file", "description": "big file"}]

    await tools["file_memory_delete"].invoke(arguments={"file_name": long_name})
    listed = json.loads(_text(await tools["file_memory_ls"].invoke()))
    assert listed == []
    # No orphaned sidecar is left behind.
    leftovers = [e.name for e in await store.list_children("user-1") if e.name != _MEMORY_INDEX_FILE_NAME]
    assert leftovers == []


async def test_consecutive_dot_names_have_independent_sidecars() -> None:
    """``notes`` and ``notes..md`` must not collide through the legacy sidecar name.

    ``notes``'s new-format sidecar used to equal the legacy sidecar name of
    ``notes..md`` (whose stem is ``notes.``). Writing ``notes`` could overwrite
    the old sidecar, and rewriting ``notes..md`` without a description could
    delete ``notes``'s description.
    """
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)
    save = tools["file_memory_write"]
    delete = tools["file_memory_delete"]
    list_files = tools["file_memory_ls"]

    await save.invoke(arguments={"file_name": "notes", "content": "plain", "description": "plain desc"})
    await save.invoke(arguments={"file_name": "notes..md", "content": "double", "description": "double desc"})

    listed = {e["name"]: e["description"] for e in json.loads(_text(await list_files.invoke()))}
    assert listed == {"notes": "plain desc", "notes..md": "double desc"}

    # Rewriting notes..md without a description must leave notes's description alone.
    await save.invoke(arguments={"file_name": "notes..md", "content": "double2"})
    listed = {e["name"]: e["description"] for e in json.loads(_text(await list_files.invoke()))}
    assert listed == {"notes": "plain desc", "notes..md": None}

    # A seeded legacy sidecar for notes..md must survive writes and clears of notes.
    legacy_store = InMemoryAgentFileStore()
    legacy_provider = FileMemoryProvider(store=legacy_store, scope="user-1")
    _, legacy_tools = await _prepare(legacy_provider)
    await legacy_store.write(_combine_paths("user-1", "notes..md"), "double")
    await legacy_store.write(_combine_paths("user-1", "notes._description.md"), "legacy double")
    await legacy_store.write(_combine_paths("user-1", "notes"), "plain")
    await legacy_tools["file_memory_write"].invoke(
        arguments={"file_name": "notes", "content": "plain2", "description": "plain desc"}
    )
    assert await legacy_store.read(_combine_paths("user-1", "notes._description.md")) == "legacy double"
    legacy_listed = {
        e["name"]: e["description"] for e in json.loads(_text(await legacy_tools["file_memory_ls"].invoke()))
    }
    assert legacy_listed == {"notes": "plain desc", "notes..md": "legacy double"}
    await legacy_tools["file_memory_write"].invoke(arguments={"file_name": "notes", "content": "plain3"})
    assert await legacy_store.read(_combine_paths("user-1", "notes._description.md")) == "legacy double"

    # Deleting notes..md must not delete notes or its description.
    await delete.invoke(arguments={"file_name": "notes..md"})
    listed = {e["name"]: e["description"] for e in json.loads(_text(await list_files.invoke()))}
    assert listed == {"notes": "plain desc"}


class _NormalizationFoldingStore(AgentFileStore):
    """Store whose identity is NFD + casefold, like a normalization-insensitive filesystem."""

    def __init__(self) -> None:
        self._files: dict[str, tuple[str, str]] = {}

    @staticmethod
    def _key(path: str) -> str:
        return unicodedata.normalize("NFD", path.strip("/")).casefold()

    async def write(self, path: str, content: str, *, overwrite: bool = True) -> None:
        key = self._key(path)
        if not overwrite and key in self._files:
            raise FileExistsError(path)
        if key in self._files:
            display = self._files[key][0]
            self._files[key] = (display, content)
        else:
            self._files[key] = (path.strip("/"), content)

    async def read(self, path: str) -> str | None:
        entry = self._files.get(self._key(path))
        return entry[1] if entry is not None else None

    async def delete(self, path: str) -> bool:
        return self._files.pop(self._key(path), None) is not None

    async def list_children(self, directory: str = "") -> list[FileStoreEntry]:
        prefix = self._key(directory)
        prefix = f"{prefix}/" if prefix else ""
        result: list[FileStoreEntry] = []
        for key, (display, _) in self._files.items():
            if not key.startswith(prefix):
                continue
            if "/" in key[len(prefix) :]:
                continue
            result.append(FileStoreEntry(display.rsplit("/", 1)[-1], FileStoreEntry.FILE))
        return result

    async def file_exists(self, path: str) -> bool:
        return self._key(path) in self._files

    async def create_directory(self, path: str) -> None:
        del path


async def test_sidecar_follows_normalization_aliases() -> None:
    """Composed and decomposed spellings must resolve to one canonical sidecar."""
    store = _NormalizationFoldingStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)
    save = tools["file_memory_write"]
    delete = tools["file_memory_delete"]
    list_files = tools["file_memory_ls"]

    composed = "\u00e9"
    decomposed = "e\u0301"

    await save.invoke(arguments={"file_name": composed, "content": "x", "description": "first"})
    await save.invoke(arguments={"file_name": decomposed, "content": "y", "description": "second"})

    sidecars = await store.list_children(_combine_paths("user-1", _DESCRIPTION_DIRECTORY))
    assert len(sidecars) == 1
    listed = json.loads(_text(await list_files.invoke()))
    assert listed[0]["description"] == "second"

    # Deleting through the other spelling removes the file and its single sidecar.
    await delete.invoke(arguments={"file_name": decomposed})
    assert await store.list_children(_combine_paths("user-1", _DESCRIPTION_DIRECTORY)) == []
    leftovers = [
        entry.name
        for entry in await store.list_children("user-1")
        if entry.name != _MEMORY_INDEX_FILE_NAME
    ]
    assert leftovers == []


async def test_alias_reuses_canonical_sidecar_for_long_names() -> None:
    """A long-name alias must reuse the canonical sidecar instead of scattering descriptions."""
    store = InMemoryAgentFileStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)
    save = tools["file_memory_write"]
    delete = tools["file_memory_delete"]
    list_files = tools["file_memory_ls"]

    # The two spellings are one file in InMemoryAgentFileStore (``lower()`` maps
    # both to ``i`` + combining dot + 231 a's).
    decomposed = "i\u0307" + "a" * 231
    composed = "\u0130" + "a" * 231

    await save.invoke(arguments={"file_name": decomposed, "content": "x", "description": "first"})
    await save.invoke(arguments={"file_name": composed, "content": "y", "description": "second"})

    sidecars = await store.list_children(_combine_paths("user-1", _DESCRIPTION_DIRECTORY))
    assert len(sidecars) == 1
    listed = json.loads(_text(await list_files.invoke()))
    assert len(listed) == 1
    assert listed[0]["description"] == "second"

    await delete.invoke(arguments={"file_name": composed})
    assert await store.list_children(_combine_paths("user-1", _DESCRIPTION_DIRECTORY)) == []
    leftovers = [
        entry.name
        for entry in await store.list_children("user-1")
        if entry.name != _MEMORY_INDEX_FILE_NAME
    ]
    assert leftovers == []


async def test_upgrade_preserves_ordinary_memory_with_previous_flat_sidecar_suffix() -> None:
    """Upgrade regression: an ordinary ``*.memory-description.md`` memory must survive sidecar operations.

    Before this change files ending in ``.memory-description.md`` were accepted
    ordinary memory names. Reserving that suffix in the flat namespace hid them
    and let writing or clearing ``notes.md``'s description overwrite or delete
    the existing memory. Sidecars now live in a subdirectory, so write, clear,
    and delete of ``notes.md`` leave the lookalike memory intact.
    """
    store = InMemoryAgentFileStore()
    lookalike_path = _combine_paths("user-1", "notes.md.memory-description.md")
    await store.write(lookalike_path, "valuable existing memory")
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)
    save = tools["file_memory_write"]
    read = tools["file_memory_read"]
    delete = tools["file_memory_delete"]
    list_files = tools["file_memory_ls"]

    # The pre-existing memory is visible and readable before any write.
    assert json.loads(_text(await list_files.invoke())) == [
        {"name": "notes.md.memory-description.md", "type": "file", "description": None}
    ]
    assert (
        _text(await read.invoke(arguments={"file_name": "notes.md.memory-description.md"}))
        == "valuable existing memory"
    )

    # Writing notes.md with a description leaves the lookalike file untouched.
    await save.invoke(arguments={"file_name": "notes.md", "content": "notes body", "description": "notes summary"})
    assert await store.read(lookalike_path) == "valuable existing memory"
    assert (
        await store.read(_combine_paths("user-1", _description_relative_path("notes.md")))
        == "notes summary"
    )
    listed = {entry["name"]: entry["description"] for entry in json.loads(_text(await list_files.invoke()))}
    assert listed == {"notes.md": "notes summary", "notes.md.memory-description.md": None}

    # Clearing the description must not delete or overwrite the lookalike either.
    await save.invoke(arguments={"file_name": "notes.md", "content": "notes body 2"})
    assert await store.read(lookalike_path) == "valuable existing memory"
    assert await store.read(_combine_paths("user-1", _description_relative_path("notes.md"))) is None
    listed = {entry["name"]: entry["description"] for entry in json.loads(_text(await list_files.invoke()))}
    assert listed == {"notes.md": None, "notes.md.memory-description.md": None}
    assert (
        _text(await read.invoke(arguments={"file_name": "notes.md.memory-description.md"}))
        == "valuable existing memory"
    )

    # Deleting notes.md must not delete the ordinary lookalike memory.
    await delete.invoke(arguments={"file_name": "notes.md"})
    assert await store.read(lookalike_path) == "valuable existing memory"
    listed = {entry["name"]: entry["description"] for entry in json.loads(_text(await list_files.invoke()))}
    assert listed == {"notes.md.memory-description.md": None}


class _StrictNameLengthStore(InMemoryAgentFileStore):
    """In-memory store that rejects path components over the 255-byte name limit."""

    @staticmethod
    def _validate(path: str) -> None:
        for segment in path.replace("\\", "/").strip("/").split("/"):
            if len(segment.encode("utf-8")) > 255:
                raise ValueError(f"File name too long: {segment!r}")

    async def write(self, path: str, content: str, *, overwrite: bool = True) -> None:
        self._validate(path)
        await super().write(path, content, overwrite=overwrite)

    async def read(self, path: str) -> str | None:
        self._validate(path)
        return await super().read(path)

    async def delete(self, path: str) -> bool:
        self._validate(path)
        return await super().delete(path)

    async def file_exists(self, path: str) -> bool:
        self._validate(path)
        return await super().file_exists(path)


async def test_overlong_legacy_sidecar_is_not_probed() -> None:
    """A 250-byte memory name has an overlong legacy sidecar; listing/clearing/deleting must work."""
    store = _StrictNameLengthStore()
    provider = FileMemoryProvider(store=store, scope="user-1")
    _, tools = await _prepare(provider)
    save = tools["file_memory_write"]
    delete = tools["file_memory_delete"]
    list_files = tools["file_memory_ls"]

    name = "z" * 250
    # The legacy derived name would be 265 bytes and probing it raises ValueError.
    await save.invoke(arguments={"file_name": name, "content": "body", "description": "summary"})
    listed = json.loads(_text(await list_files.invoke()))
    assert listed == [{"name": name, "type": "file", "description": "summary"}]

    # Clearing the description must not try to probe/delete the overlong legacy path.
    cleared = await save.invoke(arguments={"file_name": name, "content": "body2"})
    assert "written" in _text(cleared)
    listed = json.loads(_text(await list_files.invoke()))
    assert listed == [{"name": name, "type": "file", "description": None}]

    await save.invoke(arguments={"file_name": name, "content": "body3", "description": "again"})
    deleted = await delete.invoke(arguments={"file_name": name})
    assert "deleted" in _text(deleted)
    leftovers = [
        entry.name for entry in await store.list_children("user-1") if entry.name != _MEMORY_INDEX_FILE_NAME
    ]
    assert leftovers == []


# endregion
