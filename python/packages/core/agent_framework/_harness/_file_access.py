# Copyright (c) Microsoft. All rights reserved.

"""File-access harness provider exposing CRUD/search tools backed by an ``AgentFileStore``.

Unlike :class:`~agent_framework.FileMemoryProvider`, which provides memory
isolated per session by default, :class:`FileAccessProvider`
operates on a shared, persistent storage area whose contents are visible across
sessions and agents. The provider exposes tools — ``file_access_write``,
``file_access_read``, ``file_access_read_lines``, ``file_access_delete``,
``file_access_ls``, ``file_access_grep``, ``file_access_replace``, and
``file_access_replace_lines`` — by registering them on the per-invocation
:class:`~agent_framework.SessionContext` in :meth:`FileAccessProvider.before_run`.

The store abstraction is generic so callers can plug in in-memory, local-disk, or
remote-blob backends. Two backends are shipped here:

* :class:`InMemoryAgentFileStore` — dict-backed, suitable for tests.
* :class:`FileSystemAgentFileStore` — disk-backed, with traversal and symlink
  protections.
"""

from __future__ import annotations

import asyncio
import errno
import fnmatch
import logging
import os
import sys
import threading
import time
import unicodedata
import weakref
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from pathlib import Path
from typing import Annotated, Any, ClassVar, Final, Protocol, cast

import regex
from pydantic import BaseModel, Field

from .._feature_stage import ExperimentalFeature, experimental
from .._filesystem import _is_link_or_reparse_point, _storage_key_segment  # pyright: ignore[reportPrivateUsage]
from .._serialization import SerializationMixin
from .._sessions import AgentSession, ContextProvider, SessionContext
from .._telemetry import FeatureIndex, mark_feature_used
from .._tools import ApprovalMode, tool
from .._types import Content

logger = logging.getLogger(__name__)

DEFAULT_FILE_ACCESS_SOURCE_ID = "file_access"
DEFAULT_FILE_ACCESS_INSTRUCTIONS = (
    "## File Access\n"
    "You have access to a shared file storage area via the `file_access_*` tools "
    "for reading, writing, and managing files.\n"
    "These files persist beyond the current session and may be shared across "
    "sessions or agents.\n"
    "Use these tools to read input data provided by the user, write output "
    "artifacts, and manage any files the user has asked you to work with.\n\n"
    "- Never delete or overwrite existing files unless the user has explicitly "
    "asked you to do so.\n"
    "- Files may be organized into subdirectories. Use `file_access_ls` "
    "to explore the tree level by level, "
    "or `file_access_grep` to search file contents recursively across "
    "the whole store.\n"
    "- To change part of a file, find the line numbers with `file_access_grep`, "
    "read the range around them with `file_access_read_lines`, then edit with "
    "`file_access_replace_lines`. Reading the whole file first is rarely necessary."
)

# Prefix for session-derived working folders in session-scoped mode. Kept
# distinct from the other component prefixes so the same identifier under a
# different component never shares a storage location.
_ENCODED_FILE_ACCESS_SESSION_PREFIX: Final[str] = "~access-"
# Fixed namespace directory that wraps every session-scoped working folder.
# _storage_key_segment returns literal-safe identifiers (such as "session-1")
# unchanged, so without this outer segment a FileMemoryProvider and a
# session-scoped FileAccessProvider sharing one store root would derive the
# same working folder and could overwrite each other's files.
_FILE_ACCESS_WORKSPACE_NAMESPACE: Final[str] = "~access-"

# Instruction suffix appended when session-scoped mode is enabled, so the model
# does not assume files are shared outside the resolved workspace.
_SESSION_SCOPED_INSTRUCTIONS_SUFFIX = (
    "\n- Your file workspace is isolated to the current session or configured scope: files written "
    "here are not visible outside that workspace."
)

# Maximum number of characters of context to include on either side of the first
# regex match when building a result snippet.
_SEARCH_SNIPPET_RADIUS = 50

# Path complexity bounds shared by every store backend. Real filesystems cap
# these too (PATH_MAX and practical directory depth); the in-memory store's
# directory index materializes the full key of every ancestor directory, so an
# unbounded path would let a single write retain quadratic space in the path
# depth. Bounding here keeps that retention constant regardless of input, and
# rejects the same extremes the filesystem backend's OS layer would refuse.
_MAX_PATH_SEGMENTS: Final[int] = 255
_MAX_PATH_LENGTH: Final[int] = 4096

# Windows path length limits, counted the way Windows counts them: in UTF-16 code
# units, not Python code points (a supplementary character is two units). They are
# consulted only to explain an error the OS already raised (see
# :func:`_raise_if_path_too_long`); they never gate a path up front. ``MAX_PATH`` is
# 260 of those units including the drive, the separators and the terminating NUL, and
# ``CreateDirectory`` needs room for the 8.3 name it may have to synthesize, which is
# where the 248-unit directory limit comes from.
# https://learn.microsoft.com/windows/win32/fileio/maximum-file-path-limitation
_WINDOWS_MAX_PATH_CHARS: Final[int] = 260
_WINDOWS_MAX_DIRECTORY_PATH_CHARS: Final[int] = 248
# Pinned in a constant so tests can exercise both branches on any platform.
_WINDOWS_PATH_LIMITS_APPLY: Final[bool] = sys.platform == "win32"

# Hard cap on the length of a user-supplied search regex. The cap is a coarse bound on
# how much work a single pattern can describe; it does not stop a short pathological
# pattern, which is what :class:`_BoundedSearchPattern` is for.
_MAX_SEARCH_PATTERN_LENGTH = 256

# Wall-clock budget for one search, covering the whole call: every file read and every
# line matched. Enforced twice over, by :class:`_BoundedSearchPattern` inside the match
# and by :func:`_run_search_with_timeout` around the call. See
# :func:`_compile_search_regex` for why the inner bound is the one that matters.
_SEARCH_TIMEOUT_SECONDS = 10.0

# How much file content :meth:`AgentFileStore.search` accumulates before handing a batch
# to a worker thread. Sized so the per-hop cost is negligible against the scan itself while
# peak memory stays bounded no matter how many candidates a store returns.
_SCAN_BATCH_CHARS = 4_000_000

# Second flush condition, because content length alone does not bound the batch: empty files
# add nothing to the character count, so a store returning many of them would retain a tuple
# per candidate and never flush. Capping the count keeps the per-candidate overhead in the same
# order as the character budget without costing a thread hop per file.
_SCAN_BATCH_FILES = 10_000

# Errno raised by POSIX ``open`` when ``O_NOFOLLOW`` was requested and the
# leaf path component is a symbolic link. Used to translate the kernel-level
# refusal into the same :class:`ValueError` the static probe raises so the
# caller can treat the two cases uniformly.
_ELOOP = errno.ELOOP


class _SearchMatch(Protocol):
    """The part of a match object :func:`_search_file_content` uses."""

    def start(self) -> int: ...

    def end(self) -> int: ...


class _SearchPattern(Protocol):
    """The part of a compiled pattern the scan pipeline uses.

    Both :class:`re.Pattern` and :class:`_BoundedSearchPattern` satisfy this, which is
    what lets :meth:`AgentFileStore.scan_content` keep accepting a plain ``re.Pattern``
    from a third-party store while the built-in stores pass a deadline-bounded one.
    """

    @property
    def pattern(self) -> str: ...

    def search(self, string: str) -> _SearchMatch | None: ...


class _SearchTimeout(Exception):
    """Raised when a scan exhausts its deadline.

    Deliberately not an :class:`OSError` subclass. ``regex`` signals its own timeout with
    the builtin :class:`TimeoutError`, which *is* an ``OSError``, and the grep tools catch
    ``OSError`` around the search to report unreadable files -- so letting that escape as-is
    would have the timeout silently reported as a file error. This is converted to the
    documented :class:`ValueError` at the boundary by :func:`_run_search_with_timeout`.
    """


class _BoundedSearchPattern:
    """A compiled pattern that enforces one deadline across every match it performs.

    The deadline is shared rather than per-call: a pattern is matched once per line of
    every searched file, so a per-match timeout would reset thousands of times over and
    bound nothing in aggregate.
    """

    def __init__(self, compiled: Any, pattern: str, deadline: float) -> None:
        self._compiled = compiled
        self._pattern = pattern
        self._deadline = deadline

    @property
    def pattern(self) -> str:
        """The pattern string this was compiled from."""
        return self._pattern

    def search(self, string: str) -> Any:
        """Search ``string``, charging the elapsed time against the shared deadline.

        Raises:
            _SearchTimeout: When the deadline has passed, or passes mid-match.
        """
        remaining = self._deadline - time.monotonic()
        if remaining <= 0.0:
            raise _SearchTimeout
        try:
            return self._compiled.search(string, timeout=remaining)
        except TimeoutError as exc:
            raise _SearchTimeout from exc


def _compile_search_regex(pattern: str) -> _BoundedSearchPattern:
    """Compile a case-insensitive search regex, enforcing the length cap and a deadline.

    Compiled with ``regex`` rather than the standard library's ``re``. A search pattern
    comes from the model, so it is attacker-influenced: a request can carry an indirect
    prompt injection that asks for a catastrophically backtracking pattern such as
    ``(a|a)*$``. ``re`` offers no way to bound a match -- it holds the GIL for the whole
    operation and has no interruption point -- so wrapping the scan in a worker thread and
    an ``asyncio`` timeout bounds nothing: the timer cannot be scheduled, the thread cannot
    be cancelled, and the host process stops servicing unrelated work until the match
    finally returns. ``regex`` checks a deadline mid-match and releases the GIL while
    matching, which is what makes the bound real and keeps the event loop responsive.

    An invalid ``pattern`` raises :class:`regex.error` unchanged so the search tools surface
    it to the calling model, which can correct the pattern and retry. Note that
    ``regex.error`` is *not* a subclass of the standard library's ``re.error``.

    Raises:
        ValueError: When ``pattern`` exceeds ``_MAX_SEARCH_PATTERN_LENGTH``
            characters.
        regex.error: When ``pattern`` is not a valid regular expression.
    """
    if len(pattern) > _MAX_SEARCH_PATTERN_LENGTH:
        raise ValueError(
            f"Regex pattern is too long ({len(pattern)} characters). "
            f"Maximum supported length is {_MAX_SEARCH_PATTERN_LENGTH} characters."
        )
    # VERSION1 is selected explicitly rather than left to ``regex.DEFAULT_VERSION``, which is
    # a mutable process global: any library in the process can flip it and silently change how
    # these patterns parse.
    compiled = regex.compile(pattern, flags=regex.IGNORECASE | regex.VERSION1)
    # The deadline starts here, not at first match: the budget covers the whole search,
    # including the file reads the scan is interleaved with.
    return _BoundedSearchPattern(compiled, pattern, time.monotonic() + _SEARCH_TIMEOUT_SECONDS)


def _search_timeout_message() -> str:
    """Build the message for a search that ran out of budget.

    Built on demand rather than stored as a constant so it reflects the current value of
    :data:`_SEARCH_TIMEOUT_SECONDS`, which tests patch.
    """
    return (
        f"Search did not complete within {_SEARCH_TIMEOUT_SECONDS:g} seconds. The bound covers "
        "the whole search, so this is either a pathological pattern (avoid nested quantifiers "
        "such as '(a+)+') or a store too slow to read this many files in time. Narrow the "
        "pattern, or search a smaller directory."
    )


async def _run_search_with_timeout(
    work: Awaitable[list[FileSearchResult]],
) -> list[FileSearchResult]:
    """Await ``work`` under a bounded wall-clock timeout.

    A backstop around the deadline :func:`_compile_search_regex` binds into the pattern
    itself. The inner bound covers time spent matching; this one also covers a store too
    slow to read its files, which no regex deadline would catch.

    Raises:
        ValueError: When the search does not complete within
            :data:`_SEARCH_TIMEOUT_SECONDS` seconds.
    """
    try:
        return await asyncio.wait_for(work, timeout=_SEARCH_TIMEOUT_SECONDS)
    except (_SearchTimeout, TimeoutError) as exc:
        raise ValueError(_search_timeout_message()) from exc


def _combine_paths(base_path: str, relative_path: str) -> str:
    """Join a working-folder path with a relative path using forward slashes."""
    if not base_path:
        return relative_path
    if not relative_path:
        return base_path
    return f"{base_path.rstrip('/')}/{relative_path.lstrip('/')}"


def _normalize_relative_path(path: str, *, is_directory: bool = False) -> str:
    """Normalize and validate a relative store path.

    Trims surrounding whitespace, replaces backslashes with forward slashes,
    collapses repeated separators, and rejects rooted paths, drive letters, and
    ``.``/``..`` segments. When ``is_directory`` is True, an empty result is
    allowed and represents the root; otherwise an empty result is rejected and
    trailing separators are not accepted (so ``"foo/"`` does not silently
    become the file path ``"foo"``).

    This is for *paths supplied as tool arguments*. It is deliberately lossy:
    ``"a/"`` and ``"a//"`` both normalize to ``"a"``, as does the equivalent
    backslash-terminated spelling. Never use it to derive a storage namespace
    from an identifier that participates in an isolation boundary (a session ID,
    owner ID, or memory scope) — distinct identifiers would share one location.
    Use :func:`~agent_framework._filesystem._storage_key_segment` for that
    instead.

    Args:
        path: The relative path to normalize.

    Keyword Args:
        is_directory: Whether the path represents a directory (allows empty
            results and trailing separators) or a file (rejects empty results
            and trailing separators).

    Returns:
        The normalized forward-slash relative path.

    Raises:
        ValueError: When the path is rooted, starts with a drive letter, contains
            ``.``/``..`` segments, is empty for a file path, or ends with a
            separator for a file path.
        OSError: With :data:`errno.ENAMETOOLONG` when the normalized path
            exceeds ``_MAX_PATH_SEGMENTS`` segments or ``_MAX_PATH_LENGTH``
            characters, matching what a real filesystem raises for the same
            input.
    """
    if not path or not path.strip():
        if not is_directory:
            raise ValueError("A file path must not be empty or whitespace-only.")
        return ""

    # Trim surrounding whitespace so spaces never leak into file segments.
    path = path.strip()
    converted = path.replace("\\", "/")

    # For file paths reject trailing separators so a directory-shaped string
    # such as ``"foo/"`` is never silently treated as the file ``"foo"``.
    if not is_directory and converted.endswith("/"):
        raise ValueError(f"Invalid path: {path!r}. A file path must not end with a path separator.")

    normalized = converted.strip("/")

    if (
        os.path.isabs(path)
        or path.startswith(("/", "\\"))
        or (len(normalized) >= 2 and normalized[0].isalpha() and normalized[1] == ":")
    ):
        raise ValueError(
            f"Invalid path: {path!r}. Paths must be relative and must not start with '/', '\\', or a drive root."
        )

    clean_segments: list[str] = []
    for segment in normalized.split("/"):
        if not segment:
            continue
        if segment in (".", ".."):
            raise ValueError(f"Invalid path: {path!r}. Paths must not contain '.' or '..' segments.")
        clean_segments.append(segment)

    result = "/".join(clean_segments)
    if not is_directory and not result:
        raise ValueError(f"Invalid path: {path!r}. A file path must not be empty.")
    if len(clean_segments) > _MAX_PATH_SEGMENTS or len(result) > _MAX_PATH_LENGTH:
        # Check before any caller materializes ancestor prefixes of this path.
        raise OSError(errno.ENAMETOOLONG, "File name too long", path)
    return result


def _matches_glob(file_name: str, glob_pattern: str | None) -> bool:
    """Return whether ``file_name`` matches the optional glob pattern (case-insensitive).

    ``file_name`` is the forward-slash path of a file relative to the search
    directory (for a direct child this is just its basename; for a recursive
    search it may contain ``/`` separators). When ``pattern`` is ``None`` or blank
    this returns True so callers can skip filtering by passing nothing. Matching
    uses :func:`fnmatch.fnmatchcase` over a lowercased pattern/name pair to give
    consistent results across operating systems (``fnmatch.fnmatch`` is
    case-sensitive on POSIX but not on Windows). Note that with ``fnmatch`` a
    ``*`` matches any characters **including** ``/``, so ``"*.md"`` matches
    markdown files at any depth and ``"reports/*"`` matches everything under
    ``reports``.
    """
    if glob_pattern is None or not glob_pattern.strip():
        return True
    return fnmatch.fnmatchcase(file_name.lower(), glob_pattern.lower())


def _combine_search_path(directory: str, relative: str) -> str:
    """Join a search ``directory`` and a path relative to it into one store path.

    Both sides may be blank (the root, or the directory itself), so the result is
    trimmed rather than assembled with a bare ``/``.
    """
    base = directory.strip("/")
    tail = relative.strip("/")
    if not base:
        return tail
    return f"{base}/{tail}" if tail else base


def _apply_replace(content: str, old_string: str, new_string: str, replace_all: bool) -> tuple[str, int]:
    """Replace ``old_string`` with ``new_string`` in ``content``.

    Returns the new content and the number of replacements made. Raises
    :class:`ValueError` when ``old_string`` is not found, or when more than one
    occurrence exists and ``replace_all`` is ``False``.
    """
    if not old_string:
        raise ValueError("old_string must not be empty.")
    count = content.count(old_string)
    if count == 0:
        raise ValueError(f"old_string not found: {old_string!r}.")
    if count > 1 and not replace_all:
        raise ValueError(
            f"old_string occurs {count} times; pass replace_all=true to replace all, "
            "or provide a more specific old_string."
        )
    return content.replace(old_string, new_string), count


def _split_lines_keepends(content: str) -> list[str]:
    r"""Split ``content`` into lines on ``\n`` only, keeping the terminator attached.

    This is the single definition of a line used by ``read_lines``, ``replace_lines`` and the
    :class:`AgentFileStore` implementations in this package, so for those stores a ``line_number``
    obtained from ``grep`` always targets the same line in the others and stays in range. A custom
    store supplies its own :meth:`AgentFileStore.search`, which must number by this split but does
    not inherit it; nothing checks that at runtime, so a store numbering differently edits the
    wrong line silently.

    Splitting solely on ``\n`` (a trailing ``\r``
    stays attached to the line) means the result has ``len(content.split("\n"))``
    elements: a trailing ``\n`` yields a final empty (editable) line, and empty content
    yields a single empty line. ``"".join(...)`` reproduces ``content`` verbatim.
    """
    segments = content.split("\n")
    lines = [segment + "\n" for segment in segments[:-1]]
    lines.append(segments[-1])
    return lines


def _strip_line_terminator(line: str) -> str:
    r"""Return ``line`` without its trailing ``\r\n`` or ``\n``.

    A lone ``\r`` is content under the ``\n``-only split :func:`_split_lines_keepends`
    publishes, so it stays: removing it would let ``expected_line`` authorize an edit to a
    line it does not actually equal, and would hide the character from a pattern matching it.
    """
    return line[:-2] if line.endswith("\r\n") else line.removesuffix("\n")


def _apply_replace_lines(content: str, edits: list[tuple[int, str, str | None]]) -> str:
    r"""Apply literal 1-based line replacements to ``content``.

    Each ``new_line`` is written **verbatim** in place of the target line,
    including any trailing newline the caller wants to keep — the editor never
    adds a separator. An empty ``new_line`` deletes the line entirely (content
    and its terminator), and a ``new_line`` containing embedded newlines expands
    one line into several.

    When an edit carries an ``expected_line``, the current text of the target
    line must match it once both sides have their terminator stripped. That
    turns a stale or mis-numbered edit into a refusal instead of a silent
    overwrite of the wrong line.

    The comparison is against the snapshot this call was given, and the write
    that follows is unconditional, so it does not make the edit atomic. A writer
    that changes the file after the provider's read still has its change
    overwritten: the provider's lock serializes its own tools within one process,
    not other processes or other providers sharing the store. Closing that would
    need a conditional or versioned write on :class:`AgentFileStore` itself.

    Raises :class:`ValueError` when no edits are provided, when any line number
    is out of range, when a line number is targeted more than once, or when an
    ``expected_line`` does not match.
    """
    if not edits:
        raise ValueError("At least one line edit must be provided.")
    lines = _split_lines_keepends(content)
    seen: set[int] = set()
    for line_number, _, expected_line in edits:
        if line_number in seen:
            raise ValueError(f"Duplicate line_number {line_number} in edits.")
        seen.add(line_number)
        if line_number < 1 or line_number > len(lines):
            raise ValueError(f"line_number {line_number} is out of range (file has {len(lines)} lines).")
        if expected_line is not None:
            actual = _strip_line_terminator(lines[line_number - 1])
            if actual != _strip_line_terminator(expected_line):
                raise ValueError(
                    f"line_number {line_number} does not match the expected text. "
                    "Re-read the file to get current line numbers."
                )
    for line_number, new_line, _ in edits:
        lines[line_number - 1] = new_line
    return "".join(lines)


def _line_edits(edits: list[Any]) -> list[tuple[int, str, str | None]]:
    """Normalize ``replace_lines`` edits (pydantic models or dicts) to tuples.

    Each tuple is ``(line_number, new_line, expected_line)``, where
    ``expected_line`` is ``None`` when the caller did not supply one.
    """
    normalized: list[tuple[int, str, str | None]] = []
    for edit in edits:
        if isinstance(edit, Mapping):
            mapping = cast("Mapping[str, Any]", edit)
            expected = mapping.get("expected_line")
            normalized.append((
                int(mapping["line_number"]),
                str(mapping["new_line"]),
                None if expected is None else str(expected),
            ))
        else:
            expected = getattr(edit, "expected_line", None)
            normalized.append((
                int(edit.line_number),
                str(edit.new_line),
                None if expected is None else str(expected),
            ))
    return normalized


def _slice_lines(content: str, start_line: int, end_line: int | None) -> list[str]:
    """Return the 1-based inclusive ``[start_line, end_line]`` slice of ``content``, terminators kept.

    Uses :func:`_split_lines_keepends`, so a ``line_number`` from ``grep`` on one of this
    package's stores addresses the same line here and in ``replace_lines``, including the
    trailing empty line of a newline-terminated file. ``end_line`` of ``None`` reads to the end of the file, and an
    ``end_line`` past the last line is clamped rather than rejected. Validating
    ``start_line`` before clamping keeps every successful slice non-empty.

    Raises:
        ValueError: When ``start_line`` or ``end_line`` is not positive, when ``end_line``
            precedes ``start_line``, or when ``start_line`` is past the last line.
    """
    lines = _split_lines_keepends(content)
    total = len(lines)
    if start_line < 1:
        raise ValueError(f"start_line must be a positive integer, got {start_line}.")
    if end_line is not None and end_line < 1:
        raise ValueError(f"end_line must be a positive integer, got {end_line}.")
    if end_line is not None and end_line < start_line:
        raise ValueError(f"end_line ({end_line}) must not be less than start_line ({start_line}).")
    if start_line > total:
        raise ValueError(f"start_line {start_line} is out of range (file has {total} lines).")
    return lines[start_line - 1 : total if end_line is None else min(end_line, total)]


@experimental(feature_id=ExperimentalFeature.HARNESS)
class FileSearchMatch(SerializationMixin):
    """Represent one line within a file that matched a search pattern."""

    line_number: int
    line: str

    def __init__(self, line_number: int, line: str) -> None:
        r"""Initialize one search match.

        Args:
            line_number: The 1-based line number where the match was found.
            line: The matching line. Implementers should report it verbatim, terminator
                included, so it can be reused as a replacement line; unlike
                ``line_number``, that is a recommendation rather than a requirement.
        """
        if line_number < 1:
            raise ValueError("line_number must be a positive integer.")
        self.line_number = line_number
        self.line = line

    def to_dict(self, *, exclude: set[str] | None = None, exclude_none: bool = True) -> dict[str, Any]:
        """Serialize this match to a JSON-compatible dictionary.

        Overrides :meth:`SerializationMixin.to_dict` to emit an explicit,
        stable payload without the auto-injected ``type`` identifier field.
        The ``exclude`` / ``exclude_none`` arguments are accepted (and
        discarded) so the signature remains drop-in compatible with the
        mixin — callers like :meth:`SerializationMixin.to_json` always
        forward them.
        """
        del exclude, exclude_none
        return {"line_number": self.line_number, "line": self.line}

    @classmethod
    def from_dict(
        cls, raw_match: MutableMapping[str, Any], /, *, dependencies: MutableMapping[str, Any] | None = None
    ) -> FileSearchMatch:
        """Parse one search match from its dict representation."""
        del dependencies
        line_number = raw_match.get("line_number")
        line = raw_match.get("line", "")
        if not isinstance(line_number, int) or isinstance(line_number, bool):
            raise ValueError("FileSearchMatch.line_number must be an integer.")
        if not isinstance(line, str):
            raise ValueError("FileSearchMatch.line must be a string.")
        return cls(line_number=line_number, line=line)

    def __eq__(self, other: object) -> bool:
        """Return whether two matches have the same values."""
        return isinstance(other, FileSearchMatch) and self.to_dict() == other.to_dict()

    def __repr__(self) -> str:
        """Return a helpful debug representation."""
        return f"FileSearchMatch(line_number={self.line_number!r}, line={self.line!r})"


@experimental(feature_id=ExperimentalFeature.HARNESS)
class FileSearchResult(SerializationMixin):
    """Represent the search result for one file: the file name, a snippet, and the matching lines."""

    file_name: str
    snippet: str
    matching_lines: list[FileSearchMatch]

    def __init__(
        self,
        file_name: str,
        snippet: str = "",
        matching_lines: list[FileSearchMatch] | None = None,
    ) -> None:
        """Initialize one search result.

        Args:
            file_name: The name of the file that matched the search.
            snippet: A short context snippet around the first match.
            matching_lines: The list of matching lines within the file.
        """
        self.file_name = file_name
        self.snippet = snippet
        self.matching_lines = list(matching_lines) if matching_lines is not None else []

    def to_dict(self, *, exclude: set[str] | None = None, exclude_none: bool = True) -> dict[str, Any]:
        """Serialize this result to a JSON-compatible dictionary.

        Overrides :meth:`SerializationMixin.to_dict` for the same reason as
        :meth:`FileSearchMatch.to_dict`: to emit an explicit payload without
        the auto-injected ``type`` field. The ``exclude`` / ``exclude_none``
        arguments are accepted and ignored to preserve signature
        compatibility with the mixin.
        """
        del exclude, exclude_none
        return {
            "file_name": self.file_name,
            "snippet": self.snippet,
            "matching_lines": [match.to_dict() for match in self.matching_lines],
        }

    @classmethod
    def from_dict(
        cls, raw_result: MutableMapping[str, Any], /, *, dependencies: MutableMapping[str, Any] | None = None
    ) -> FileSearchResult:
        """Parse one search result from its dict representation."""
        del dependencies
        file_name = raw_result.get("file_name", "")
        snippet = raw_result.get("snippet", "")
        raw_matching_lines = raw_result.get("matching_lines", [])
        if not isinstance(file_name, str):
            raise ValueError("FileSearchResult.file_name must be a string.")
        if not isinstance(snippet, str):
            raise ValueError("FileSearchResult.snippet must be a string.")
        if not isinstance(raw_matching_lines, list):
            raise ValueError("FileSearchResult.matching_lines must be a list.")
        matching_lines: list[FileSearchMatch] = []
        for item in cast(list[object], raw_matching_lines):
            if not isinstance(item, Mapping):
                raise ValueError("FileSearchResult.matching_lines elements must be mappings.")
            matching_lines.append(FileSearchMatch.from_dict(cast(MutableMapping[str, Any], item)))
        return cls(file_name=file_name, snippet=snippet, matching_lines=matching_lines)

    def __eq__(self, other: object) -> bool:
        """Return whether two results have the same values."""
        return isinstance(other, FileSearchResult) and self.to_dict() == other.to_dict()

    def __repr__(self) -> str:
        """Return a helpful debug representation."""
        return (
            "FileSearchResult("
            f"file_name={self.file_name!r}, snippet={self.snippet!r}, matching_lines={self.matching_lines!r})"
        )


@experimental(feature_id=ExperimentalFeature.HARNESS)
class FileStoreEntry(SerializationMixin):
    """Represent one entry in a directory listing: a file or a subdirectory."""

    #: ``type`` value for a file entry.
    FILE: ClassVar[str] = "file"
    #: ``type`` value for a subdirectory entry.
    DIRECTORY: ClassVar[str] = "directory"

    name: str
    type: str

    def __init__(self, name: str, type: str) -> None:
        """Initialize one directory-listing entry.

        Args:
            name: The entry's name (not a full path), relative to the directory
                being listed.
            type: Either ``"file"`` or ``"directory"`` (see :attr:`FILE` and
                :attr:`DIRECTORY`).
        """
        if type not in (FileStoreEntry.FILE, FileStoreEntry.DIRECTORY):
            raise ValueError(f"type must be {FileStoreEntry.FILE!r} or {FileStoreEntry.DIRECTORY!r}, got {type!r}.")
        self.name = name
        self.type = type

    def to_dict(self, *, exclude: set[str] | None = None, exclude_none: bool = True) -> dict[str, Any]:
        """Serialize this entry to a JSON-compatible dictionary.

        Overrides :meth:`SerializationMixin.to_dict` for the same reason as
        :meth:`FileSearchResult.to_dict`: to emit an explicit payload without
        the auto-injected ``type`` field. The ``exclude`` / ``exclude_none``
        arguments are accepted and ignored to preserve signature
        compatibility with the mixin.
        """
        del exclude, exclude_none
        return {"name": self.name, "type": self.type}

    @classmethod
    def from_dict(
        cls, raw_entry: MutableMapping[str, Any], /, *, dependencies: MutableMapping[str, Any] | None = None
    ) -> FileStoreEntry:
        """Parse one directory-listing entry from its dict representation."""
        del dependencies
        name = raw_entry.get("name", "")
        entry_type = raw_entry.get("type")
        if not isinstance(name, str):
            raise ValueError("FileStoreEntry.name must be a string.")
        if not isinstance(entry_type, str):
            raise ValueError("FileStoreEntry.type must be a string.")
        return cls(name=name, type=entry_type)

    def __eq__(self, other: object) -> bool:
        """Return whether two entries have the same values."""
        return isinstance(other, FileStoreEntry) and self.to_dict() == other.to_dict()

    def __repr__(self) -> str:
        """Return a helpful debug representation."""
        return f"FileStoreEntry(name={self.name!r}, type={self.type!r})"


def _search_file_content(file_name: str, content: str, search_pattern: _SearchPattern) -> FileSearchResult | None:
    r"""Search one file's content and return a :class:`FileSearchResult` if any lines match.

    Lines are split by :func:`_split_lines_keepends` and reported verbatim, terminator
    included, so a match can be fed straight back to ``replace_lines`` as a ``new_line``
    without losing a ``\r\n``. The pattern is matched against the line without its
    trailing terminator, so ``$`` anchors to the end of the line's text even on a CRLF
    file, and conversely a pattern matching a literal ``\r`` does not match the one a
    CRLF line ends with. A snippet of up to ``±_SEARCH_SNIPPET_RADIUS`` characters around
    the first match is included. Returns ``None`` when no lines match.
    """
    lines = _split_lines_keepends(content)
    matching_lines: list[FileSearchMatch] = []
    first_snippet: str | None = None
    line_start_offset = 0

    for line_number, line in enumerate(lines, start=1):
        # Inlined rather than calling _strip_line_terminator: this runs once per line of
        # every searched file, and the extra call is measurable on a large corpus.
        # Same rule as _strip_line_terminator: a lone \r is content, so only a whole
        # \r\n comes off.
        scanned = line[:-2] if line.endswith("\r\n") else line.removesuffix("\n")
        match = search_pattern.search(scanned)
        if match is not None:
            matching_lines.append(FileSearchMatch(line_number=line_number, line=line))
            if first_snippet is None:
                char_index = line_start_offset + match.start()
                snippet_start = max(0, char_index - _SEARCH_SNIPPET_RADIUS)
                snippet_end = min(len(content), char_index + (match.end() - match.start()) + _SEARCH_SNIPPET_RADIUS)
                first_snippet = content[snippet_start:snippet_end]
        # Advance past this line; its terminator is already part of its length.
        line_start_offset += len(line)

    if not matching_lines:
        return None
    return FileSearchResult(
        file_name=file_name,
        snippet=first_snippet or "",
        matching_lines=matching_lines,
    )


@experimental(feature_id=ExperimentalFeature.HARNESS)
class AgentFileStore(ABC):
    """Abstract base class for file storage operations used by :class:`FileAccessProvider`.

    All paths are relative to an implementation-defined root. Implementations may
    map these paths to a local file system, in-memory store, remote blob storage,
    or other mechanisms. Paths use forward slashes as separators and must not
    escape the root (e.g., via ``..`` segments). Implementations are responsible
    for enforcing that invariant.
    """

    @abstractmethod
    async def write(self, path: str, content: str, *, overwrite: bool = True) -> None:
        """Write ``content`` to the file at ``path``.

        Args:
            path: The relative path of the file to write.
            content: The content to write to the file.

        Keyword Args:
            overwrite: When ``True`` (default) any existing file is replaced.
                When ``False`` the implementation must perform an atomic
                exclusive create and raise :class:`FileExistsError` if a file
                already exists at ``path``.

        Raises:
            FileExistsError: When ``overwrite`` is ``False`` and a file already
                exists at ``path``.
        """

    @abstractmethod
    async def read(self, path: str) -> str | None:
        """Read the content of the file at ``path``.

        Args:
            path: The relative path of the file to read.

        Returns:
            The file content, or ``None`` if the file does not exist.
        """

    @abstractmethod
    async def delete(self, path: str) -> bool:
        """Delete the file at ``path``.

        Args:
            path: The relative path of the file to delete.

        Returns:
            ``True`` if the file was deleted; ``False`` if it did not exist.
        """

    @abstractmethod
    async def list_children(self, directory: str = "") -> list[FileStoreEntry]:
        """List the direct child files and subdirectories of ``directory``.

        Args:
            directory: The relative directory path to list. Use ``""`` for the root.

        Returns:
            The direct children of ``directory`` as :class:`FileStoreEntry`
            instances (names only, not full paths), each tagged as a file or a
            directory. Implementations should return subdirectories before files.
        """

    @abstractmethod
    async def file_exists(self, path: str) -> bool:
        """Return whether a file exists at ``path``.

        Args:
            path: The relative path of the file to check.
        """

    @staticmethod
    def split_lines(content: str) -> list[str]:
        r"""Split ``content`` into the lines this store's line numbers address.

        This is the published definition of a line for the whole file-access
        surface: ``read_lines``, ``replace_lines`` and every ``line_number``
        reported by :meth:`search` are coordinates in this list. Splitting is on
        ``\n`` only, with the terminator kept attached, so a trailing ``\r``
        stays on its line, a trailing ``\n`` yields a final empty (editable)
        line, and ``"".join(...)`` reproduces ``content`` verbatim.

        A store that overrides :meth:`search` must number its matches by this
        split — otherwise ``grep`` and the line editor disagree and an edit
        lands on the wrong line. The rule is per-SDK: it is not required to
        match the .NET implementation, only to be consistent within this one.
        """
        return _split_lines_keepends(content)

    @staticmethod
    def scan_content(file_name: str, content: str, regex: _SearchPattern) -> FileSearchResult | None:
        """Find every line of ``content`` matching ``regex``, numbered by :meth:`split_lines`.

        This is the numbering primitive the base :meth:`search` uses, published so a
        store that supplies its own :meth:`search` can produce aligned results
        rather than re-deriving them. Lines are reported verbatim, terminator
        included; the pattern is matched against the line without its terminator.

        Args:
            file_name: The name recorded on the result, relative to the searched directory.
            content: The file's full text.
            regex: A compiled pattern, normally from the same source string passed
                to :meth:`search`. Anything exposing ``pattern`` and ``search`` works,
                including a plain :class:`re.Pattern`. Note that a store passing its own
                ``re.Pattern`` here opts out of the deadline the built-in stores apply,
                and so must bound a model-supplied pattern by other means -- see
                :func:`_compile_search_regex` for why ``re`` cannot be interrupted.

        Returns:
            The match metadata, or ``None`` when no line matches.
        """
        return _search_file_content(file_name, content, regex)

    async def find_matching_files(
        self,
        directory: str,
        regex_pattern: str,
        glob_pattern: str | None = None,
        *,
        recursive: bool = False,
    ) -> list[str]:
        """Return the names of the files that **may** satisfy this search.

        A candidate is a file whose content **may** contain text matching ``regex_pattern`` and
        whose name **may** match ``glob_pattern``. This is the hook a store uses to narrow the
        search to the files worth reading. Semantics are deliberately a **superset**:
        returning a file that turns out not to match is harmless — the base
        :meth:`search` re-scans every candidate and discards it — while omitting
        a file loses the match. A backend with a native search index should
        override this and push ``regex_pattern`` down to it, widening rather than
        guessing where the dialect cannot express the pattern.

        The default implementation has no index to narrow with, so it walks :meth:`list_children`
        and returns every file in scope, leaving :meth:`search` to read and scan all of them.
        Override this when the backing store can answer either question more cheaply than that —
        a name index for ``glob_pattern``, a content or full-text index for ``regex_pattern`` — and
        return the candidates it finds. That is the whole purpose of the hook: the store does the
        narrowing it is good at, and the base keeps the scanning and the line numbering. Overriding
        :meth:`search` instead is also supported, but then line numbering is the store's
        responsibility (see :meth:`split_lines`), and nothing checks it at runtime.

        Args:
            directory: The relative directory to search. Use ``""`` for the root.
            regex_pattern: The pattern :meth:`search` was called with, as a hint. It is the bare
                source string: :meth:`search` compiles it **case-insensitively**, so an index
                queried case-sensitively with it will miss files and silently lose those matches.
            glob_pattern: The same optional glob :meth:`search` received, matched
                against each file's path relative to ``directory``, also
                **case-insensitively**. The same rule applies: widen rather than narrow when
                the backend cannot reproduce that, since returning only case-exact names
                drops files the caller would have got.

        Keyword Args:
            recursive: When ``False`` (default) only direct children are in scope.

        Returns:
            File paths relative to ``directory``, using forward slashes.
        """
        del regex_pattern  # No index to narrow with here; a native backend overrides this.
        names: list[str] = []
        pending: list[str] = [""]
        while pending:
            relative_dir = pending.pop()
            listed = await self.list_children(_combine_search_path(directory, relative_dir))
            for entry in listed:
                child = f"{relative_dir}/{entry.name}".lstrip("/")
                if entry.type == FileStoreEntry.DIRECTORY:
                    if recursive:
                        pending.append(child)
                elif _matches_glob(child, glob_pattern):
                    names.append(child)
        return names

    async def search(
        self,
        directory: str,
        regex_pattern: str,
        glob_pattern: str | None = None,
        *,
        recursive: bool = False,
    ) -> list[FileSearchResult]:
        """Search files in ``directory`` for content matching ``regex_pattern``.

        The base implementation asks :meth:`find_matching_files` which files to
        consider, then reads and scans each one itself, so every ``line_number``
        it reports is a coordinate in :meth:`split_lines` by construction and a
        number from ``grep`` always addresses the same line in ``read_lines`` and
        ``replace_lines``. Store I/O stays on the event loop; only the
        model-supplied regex runs in a worker thread.

        Overriding this method is supported — a backend that can perform the
        whole search natively should — but the override then owns line numbering.
        An override must report ``line_number`` as a 1-based coordinate into
        :meth:`split_lines` of the same content :meth:`read` returns, and should
        report the matching line verbatim, terminator included;
        :meth:`scan_content` produces both correctly. Numbering against anything
        else is a bug with a silent failure mode: the search looks correct, and
        the damage appears later when a line edit applies to a line the caller
        never saw. Cover it with a test that greps and then edits by the reported
        number.

        Args:
            directory: The relative directory to search. Use ``""`` for the root.
            regex_pattern: A regular expression matched against file contents
                (case-insensitive). For example, ``"error|warning"`` matches lines
                containing ``"error"`` or ``"warning"``.
            glob_pattern: An optional glob pattern (case-insensitive) used to
                filter which files are searched. The pattern is matched against
                each file's path **relative to** ``directory`` (forward slashes).
                When ``None`` or blank, every file in scope is searched.

        Keyword Args:
            recursive: When ``False`` (default) only the direct children of
                ``directory`` are searched. When ``True`` every descendant file is
                searched.

        Returns:
            The list of files whose content matched, with snippet and matching
            line metadata. Each result's ``file_name`` is the path relative to
            ``directory`` (forward slashes).

        Raises:
            ValueError: When the search does not complete within
                :data:`_SEARCH_TIMEOUT_SECONDS` seconds.
        """
        search_pattern = _compile_search_regex(regex_pattern)
        return await _run_search_with_timeout(
            self._scan_candidate_files(directory, search_pattern, glob_pattern, recursive)
        )

    async def _scan_candidate_files(
        self,
        directory: str,
        search_pattern: _SearchPattern,
        glob_pattern: str | None,
        recursive: bool,
    ) -> list[FileSearchResult]:
        """Read and scan each candidate from :meth:`find_matching_files`.

        The glob and the non-recursive rule are re-applied here so a store that
        over-returns (which :meth:`find_matching_files` explicitly permits)
        cannot widen the caller's scope.
        """
        names = await self.find_matching_files(directory, search_pattern.pattern, glob_pattern, recursive=recursive)
        results: list[FileSearchResult] = []
        batch: list[tuple[str, str]] = []
        batch_chars = 0

        def scan_batch(pending: list[tuple[str, str]]) -> list[FileSearchResult]:
            found: list[FileSearchResult] = []
            for candidate_name, candidate_content in pending:
                # Called on the class, not the instance: a store that overrides the public
                # scan_content must not be able to skew the numbers while still counting as
                # aligned by construction.
                result = AgentFileStore.scan_content(candidate_name, candidate_content, search_pattern)
                if result is not None:
                    found.append(result)
            return found

        for name in names:
            if not _matches_glob(name, glob_pattern) or (not recursive and "/" in name):
                continue
            try:
                content = await self.read(_combine_search_path(directory, name))
            except (OSError, ValueError):
                # ``read`` raises ValueError for non-UTF-8 bytes and for symlinked paths, and
                # OSError for a file deleted or made unreadable under us. Skip either so one
                # unreadable file cannot abort the whole search, mirroring
                # FileSystemAgentFileStore's own behaviour.
                logger.warning("Skipping unreadable file during search: %s", name)
                continue
            if content is None:
                continue  # Deleted between enumeration and read.
            batch.append((name, content))
            batch_chars += len(content)
            # Scan in batches rather than one file at a time: the offload exists to keep
            # a pathological regex off the event loop, and one hop per file costs more
            # than the scan itself once per-file work is sub-millisecond. Bounding the
            # batch by size rather than count keeps peak memory independent of how many
            # candidates the store returned, and the count cap covers the case where the
            # content itself is empty.
            if batch_chars >= _SCAN_BATCH_CHARS or len(batch) >= _SCAN_BATCH_FILES:
                results.extend(await asyncio.to_thread(scan_batch, batch))
                batch = []
                batch_chars = 0
        if batch:
            results.extend(await asyncio.to_thread(scan_batch, batch))
        return results

    @abstractmethod
    async def create_directory(self, path: str) -> None:
        """Ensure ``path`` exists as a directory, creating it if necessary."""

    async def delete_directory(self, path: str) -> bool:
        """Delete the empty directory at ``path``.

        Args:
            path: The relative path of the directory to delete.

        Returns:
            ``True`` if an empty directory was removed; ``False`` if it did not
            exist, was not a directory, or still held entries. Backends that
            cannot remove directories return ``False`` rather than raising.

        ``delete`` stays file-only so backends remain interchangeable; this is
        the supported way to release an explicitly created directory (for
        example a session-scoped working folder) once it is empty.
        """
        return False


@experimental(feature_id=ExperimentalFeature.HARNESS)
class InMemoryAgentFileStore(AgentFileStore):
    """An in-memory :class:`AgentFileStore` backed by a dict.

    Suitable for tests and lightweight scenarios where persistence is not
    required. Directory concepts are simulated using path prefixes — no explicit
    directory structure is maintained.
    """

    def __init__(self) -> None:
        """Initialize an empty in-memory file store."""
        # Keys are case-insensitive (normalized + lowercased) so the store
        # behaves consistently on case-insensitive deployments. Each entry
        # also records the *original* normalized path so ``list_children`` and
        # ``search`` return display names that match what the caller
        # wrote, mirroring how :class:`FileSystemAgentFileStore` preserves the
        # on-disk casing.
        self._files: dict[str, tuple[str, str]] = {}
        self._dir_counts: dict[str, int] = {}
        self._explicit_dirs: dict[str, str] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _key(path: str) -> str:
        return _normalize_relative_path(path).lower()

    @staticmethod
    def _ancestor_keys(key: str) -> list[str]:
        """Return all strict ancestor directory keys in top-down order in linear time."""
        ancestors: list[str] = []
        idx = key.find("/")
        while idx != -1:
            ancestors.append(key[:idx])
            idx = key.find("/", idx + 1)
        return ancestors

    async def write(self, path: str, content: str, *, overwrite: bool = True) -> None:
        """Write ``content`` to the file at ``path``.

        When ``overwrite`` is ``False`` the check-and-write happens under the
        store lock so concurrent callers cannot both observe a missing file
        and race to create it.
        """
        display = _normalize_relative_path(path)
        key = display.lower()
        async with self._lock:
            ancestors = self._ancestor_keys(key)
            for ancestor in ancestors:
                if ancestor in self._files:
                    raise NotADirectoryError(f"Not a directory: {path!r}")
            if self._dir_counts.get(key, 0) > 0 or key in self._explicit_dirs:
                raise IsADirectoryError(f"Is a directory: {path!r}")
            if not overwrite and key in self._files:
                raise FileExistsError(f"File already exists: {path!r}")
            is_new_file = key not in self._files
            if is_new_file:
                self._files[key] = (display, content)
                for ancestor in ancestors:
                    self._dir_counts[ancestor] = self._dir_counts.get(ancestor, 0) + 1
            else:
                # Overwriting through a differently-cased path updates the same
                # file without renaming it — that is what a case-insensitive
                # filesystem does — so keep the display name recorded when the
                # file was created. Callers that derive stable identities from
                # the stored name (such as FileMemoryProvider's description
                # sidecars) would otherwise see it flip with each spelling.
                previous_display = self._files[key][0]
                self._files[key] = (previous_display, content)

    async def read(self, path: str) -> str | None:
        """Return the file content, or ``None`` if the file does not exist."""
        key = self._key(path)
        async with self._lock:
            entry = self._files.get(key)
        return entry[1] if entry is not None else None

    async def delete(self, path: str) -> bool:
        """Delete the file and return whether anything was removed.

        Deleting is file-only, matching :class:`FileSystemAgentFileStore`: a
        path that names a directory (explicitly created or holding stored
        descendants) is never removed and returns ``False``. Use
        :meth:`delete_directory` to release an empty explicitly created
        directory.
        """
        key = self._key(path)
        async with self._lock:
            if key in self._explicit_dirs or self._dir_counts.get(key, 0) > 0:
                return False
            removed = self._files.pop(key, None)
            if removed is None:
                return False
            for ancestor in self._ancestor_keys(key):
                new_count = self._dir_counts[ancestor] - 1
                if new_count <= 0:
                    del self._dir_counts[ancestor]
                else:
                    self._dir_counts[ancestor] = new_count
            return True

    async def delete_directory(self, path: str) -> bool:
        """Delete the empty explicitly created directory at ``path``.

        The directory is removed only when it is empty: nothing is stored under
        it and no other explicit directory is nested below it. This keeps the
        file-only ``delete`` contract while giving session-scoped directories a
        lifecycle instead of staying in the shared map forever.
        """
        normalized = _normalize_relative_path(path, is_directory=True)
        if not normalized:
            # The empty path is the store root, which is not an explicitly
            # created directory this method releases.
            return False
        key = normalized.lower()
        async with self._lock:
            if key not in self._explicit_dirs:
                return False
            if self._dir_counts.get(key, 0) > 0:
                return False
            prefix = key + "/"
            if any(other != key and other.startswith(prefix) for other in self._explicit_dirs):
                return False
            del self._explicit_dirs[key]
            return True

    async def list_children(self, directory: str = "") -> list[FileStoreEntry]:
        """Return the direct child files and subdirectories of ``directory``.

        Subdirectories are returned before files. Entry names preserve the
        *original-case* paths that were written, so a caller that does
        ``write("Plan.MD", ...)`` then ``list_children()`` gets back ``"Plan.MD"``
        rather than ``"plan.md"``. This matches the behaviour of
        :class:`FileSystemAgentFileStore` on case-preserving filesystems.

        A subdirectory is the first path segment of any stored key whose
        remainder (after the directory prefix) still contains a ``/`` separator;
        distinct first segments are de-duplicated case-insensitively.
        """
        prefix = _normalize_relative_path(directory, is_directory=True).lower()
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        prefix_depth = prefix.count("/")
        async with self._lock:
            file_entries = [(key, display) for key, (display, _) in self._files.items()]
            dir_entries = list(self._explicit_dirs.items())
        files: list[str] = []
        directories: list[str] = []
        seen_dirs: set[str] = set()
        for key, display in file_entries:
            if not key.startswith(prefix):
                continue
            # Unicode lowercasing can change character counts, so key offsets
            # cannot be used to slice the original display path.
            remainder = display.split("/", prefix_depth)[-1]
            segment, separator, _ = remainder.partition("/")
            if not separator:
                files.append(remainder)
            elif segment:
                segment_key = segment.lower()
                if segment_key in seen_dirs:
                    continue
                seen_dirs.add(segment_key)
                directories.append(segment)
        for key, display in dir_entries:
            if not key.startswith(prefix) or key == prefix.rstrip("/"):
                continue
            remainder = display.split("/", prefix_depth)[-1]
            segment, _, _ = remainder.partition("/")
            if segment:
                segment_key = segment.lower()
                if segment_key in seen_dirs:
                    continue
                seen_dirs.add(segment_key)
                directories.append(segment)
        results: list[FileStoreEntry] = [FileStoreEntry(name, FileStoreEntry.DIRECTORY) for name in directories]
        results.extend(FileStoreEntry(name, FileStoreEntry.FILE) for name in files)
        return results

    async def file_exists(self, path: str) -> bool:
        """Return whether the file exists."""
        key = self._key(path)
        async with self._lock:
            return key in self._files

    async def search(
        self,
        directory: str,
        regex_pattern: str,
        glob_pattern: str | None = None,
        *,
        recursive: bool = False,
    ) -> list[FileSearchResult]:
        """Search file contents for ``regex_pattern`` matches.

        Snapshots the entries under the store lock and offloads the regex scan
        to a worker thread with a bounded timeout so a pathological pattern
        cannot stall the event loop. Returned :class:`FileSearchResult`
        instances use the *original-case* file names so the result mirrors
        what :class:`FileSystemAgentFileStore` would produce. The glob and each
        result's ``file_name`` are relative to ``directory``; when ``recursive``
        is ``True`` all descendants are searched and the relative path may
        contain ``/`` separators.
        """
        prefix = _normalize_relative_path(directory, is_directory=True).lower()
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        prefix_depth = prefix.count("/")
        search_pattern = _compile_search_regex(regex_pattern)

        async with self._lock:
            entries = [(key, display, content) for key, (display, content) in self._files.items()]

        def scan() -> list[FileSearchResult]:
            results: list[FileSearchResult] = []
            for key, display, file_content in entries:
                if not key.startswith(prefix):
                    continue
                relative_key = key[len(prefix) :]
                if not recursive and "/" in relative_key:
                    continue
                relative_display = display.split("/", prefix_depth)[-1]
                if not _matches_glob(relative_display, glob_pattern):
                    continue
                result = AgentFileStore.scan_content(relative_display, file_content, search_pattern)
                if result is not None:
                    results.append(result)
            return results

        return await _run_search_with_timeout(asyncio.to_thread(scan))

    async def create_directory(self, path: str) -> None:
        """Ensure the directory at ``path`` exists."""
        display = _normalize_relative_path(path, is_directory=True)
        key = display.lower()
        if not key:
            return
        async with self._lock:
            ancestors = self._ancestor_keys(key)
            for ancestor in ancestors:
                if ancestor in self._files:
                    raise FileExistsError(f"File already exists: {ancestor!r}")
            if key in self._files:
                raise FileExistsError(f"File already exists: {key!r}")
            if key not in self._explicit_dirs:
                idx_display = 0
                for ancestor in ancestors:
                    next_slash = display.find("/", idx_display)
                    if next_slash != -1:
                        ancestor_display = display[:next_slash]
                        idx_display = next_slash + 1
                    else:
                        ancestor_display = display
                    if ancestor not in self._explicit_dirs:
                        self._explicit_dirs[ancestor] = ancestor_display
                self._explicit_dirs[key] = display


def _windows_path_length(path: Path) -> int:
    """Return the length Windows measures for *path*, in UTF-16 code units.

    Windows path limits are expressed in UTF-16 code units, while ``len`` on a Python
    string counts Unicode code points. A supplementary character such as an emoji is one
    code point but two UTF-16 units, so counting code points would understate the path
    and could miss a genuine length failure.
    """
    return len(str(path).encode("utf-16-le", "surrogatepass")) // 2


def _raise_if_path_too_long(exc: OSError, path: Path, *, limit: int) -> None:
    """Re-raise an over-long Windows path failure as :data:`errno.ENAMETOOLONG`.

    Without long-path support Windows reports a path past its limit as a missing path,
    which CPython surfaces as :class:`FileNotFoundError`. Callers then go looking for a
    bug in their own path handling instead of shortening the key.

    Only that missing-path symptom is rewritten. A collision or a permission failure has
    its own exception type and must keep it, even when the path happens to be over the
    limit: with long-path support enabled Windows reports those directly, and relabeling
    them as a length problem would hide the real cause.

    The length is used only to explain an error that already happened. Nothing here
    rejects a path before it is used, so a host with long-path support behaves exactly as
    before and every in-limit path stays untouched. The rewrite additionally requires a
    prefix inside the limit to exist; without one the path is missing for an ordinary
    reason and the original error is the accurate one.
    """
    if not _WINDOWS_PATH_LIMITS_APPLY or not isinstance(exc, FileNotFoundError):
        return
    if _windows_path_length(path) < limit:
        return
    prefix = path
    while _windows_path_length(prefix) >= limit:
        parent = prefix.parent
        if parent == prefix:
            return
        prefix = parent
    if not prefix.exists():
        return
    raise OSError(errno.ENAMETOOLONG, "File name too long", str(path)) from exc


@experimental(feature_id=ExperimentalFeature.HARNESS)
class FileSystemAgentFileStore(AgentFileStore):
    """A disk-backed :class:`AgentFileStore` rooted under a configurable directory.

    All paths are resolved relative to the root directory provided at
    construction time. Lexical path traversal attempts (for example, via ``..``
    segments or absolute paths) are rejected with :class:`ValueError`. The root
    directory is created lazily on the first write (or ``create_directory``)
    rather than at construction, so constructing a store never touches the
    filesystem and is safe in read-only working directories.

    Symbolic links and reparse points anywhere along the resolved path are
    rejected on read, write, delete, list, and existence checks. The check is
    a probe followed by an open: on POSIX the open also passes ``O_NOFOLLOW``
    so the kernel refuses if the leaf segment becomes a symlink between the
    probe and the open. On Windows the protection is best-effort: it covers
    the static case (a symlink already exists when the call is made) but
    cannot cover an adversarial caller that swaps a parent directory for a
    symlink between the probe and the file open. This store is designed for
    single-tenant or co-operating-tenant use; it is not a sandbox against a
    hostile process that shares the root directory.

    On Windows the length of the resolved path (root plus key) is limited to 260 UTF-16
    code units for a file and 248 for a directory unless long-path support is enabled
    (``LongPathsEnabled``). :meth:`write` reports that limit as :class:`OSError` with
    :data:`errno.ENAMETOOLONG` instead of the ``FileNotFoundError`` the OS raises, so a
    caller can tell "too long" apart from "missing". The limit only renames a failure
    the OS already produced; paths are never rejected up front, and a host with
    long-path support behaves exactly as before. :class:`InMemoryAgentFileStore` has no
    such limit, so the two backends still differ at that bound.
    """

    # Case aliases can identify the same file while having different Path hashes.
    _DELETE_LOCK: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self, root_directory: str | os.PathLike[str]) -> None:
        """Initialize the file-system store.

        The root directory is **not** created here; construction performs no
        filesystem writes. The directory is created lazily on the first
        ``write`` (or ``create_directory``) call, so a store can be
        constructed in a read-only working directory and only fails if a write
        is actually attempted.

        Args:
            root_directory: The directory under which all files are stored.
                Created lazily on first write if it does not exist.
        """
        raw_root = os.fspath(root_directory)
        if not raw_root or not raw_root.strip():
            raise ValueError("root_directory must not be empty or whitespace-only.")
        root_path = Path(raw_root).resolve()
        self._root_path = root_path

    @property
    def root_path(self) -> Path:
        """Return the resolved root directory."""
        return self._root_path

    def _resolve_safe_path(self, relative_path: str) -> Path:
        """Resolve a relative file path safely under the root directory.

        Symbolic links and reparse points are detected on the *unresolved* path
        before any call to :meth:`~pathlib.Path.resolve`. ``Path.resolve``
        collapses symbolic links, so probing for them on a resolved path would
        either silently follow in-root symlinks or produce a misleading
        "escapes the root" error for out-of-root targets. Checking the
        unresolved candidate first keeps the rejection deterministic and gives
        the caller the specific symlink error.

        The probe is followed by the actual open, so there is an unavoidable
        race window in which a concurrent writer on the host can swap an
        intermediate path segment for a symlink. The open path mitigates the
        common case by passing ``O_NOFOLLOW`` on POSIX so the kernel refuses
        if the *leaf* segment becomes a symlink between the probe and the
        open. The Windows ``open`` API has no equivalent flag and intermediate
        directory swaps cannot be closed from user space on either platform.
        """
        normalized = _normalize_relative_path(relative_path)
        candidate = self._root_path / normalized
        self._throw_if_contains_symlink(candidate)
        resolved = candidate.resolve()
        try:
            resolved.relative_to(self._root_path)
        except ValueError as exc:
            raise ValueError(f"Invalid path: {relative_path!r}. The resolved path escapes the root directory.") from exc
        return resolved

    def _resolve_safe_directory_path(self, relative_directory: str) -> Path:
        """Resolve a relative directory path safely under the root directory.

        Empty and whitespace-only inputs both resolve to the root directory,
        matching the behavior of ``_normalize_relative_path(..., is_directory=True)``
        and the convention used by :class:`InMemoryAgentFileStore`.

        The root is screened here rather than trusted. Every other directory reaches
        :meth:`_resolve_safe_path`, which rejects a link on any segment; the root itself
        never passed through that, so a planted or swapped root was walked as-is. The
        root is created lazily, so it can be a link before first use as easily as after.
        """
        normalized = _normalize_relative_path(relative_directory, is_directory=True)
        if not normalized:
            # ``lexists`` rather than ``exists``: the root is created lazily, so a missing one is
            # normal and must stay cheap, but a dangling link still has to be rejected rather than
            # read as absent.
            if os.path.lexists(self._root_path):
                if _is_link_or_reparse_point(self._root_path):
                    raise ValueError("Invalid path: the resolved path contains a symbolic link or reparse point.")
                if self._root_path.resolve() != self._root_path:
                    raise ValueError("Invalid path: the resolved path escapes the root directory.")
            return self._root_path
        return self._resolve_safe_path(normalized)

    def _throw_if_contains_symlink(self, candidate: Path) -> None:
        """Reject any segment between the root and ``candidate`` that is a symlink/reparse point.

        Walks each ancestor down from the root on the *unresolved* candidate so
        ``Path.lstat`` observes the on-disk entries instead of their canonical
        targets. Stops once a segment does not exist on disk so write scenarios
        remain allowed.
        """
        try:
            relative_parts = candidate.relative_to(self._root_path).parts
        except ValueError:
            # ``_resolve_safe_path`` already validates containment; an
            # unrelated path here would mean we were called with a path that
            # never belonged to the root in the first place.
            raise ValueError("Invalid path: the resolved path is not under the root directory.") from None

        current = self._root_path
        for segment in relative_parts:
            current = current / segment
            try:
                is_link = _is_link_or_reparse_point(current)
            except FileNotFoundError:
                break
            except NotADirectoryError as exc:
                raise NotADirectoryError(f"Parent path is not a directory: {current}") from exc
            except OSError as exc:
                # Fail closed: if we cannot verify whether a segment is a
                # symlink/reparse point we refuse the operation rather than
                # silently allow access that may escape the root.
                probed_path = current.relative_to(self._root_path).as_posix()
                raise ValueError(
                    f"Invalid path: unable to verify whether {probed_path!r} is a symbolic link or reparse point."
                ) from exc
            if is_link:
                raise ValueError("Invalid path: the resolved path contains a symbolic link or reparse point.")

    async def write(self, path: str, content: str, *, overwrite: bool = True) -> None:
        """Write ``content`` to the file at ``path``.

        When ``overwrite`` is ``False`` the file is created using
        ``O_CREAT | O_EXCL`` so the underlying ``open`` call performs an
        atomic exclusive create and raises :class:`FileExistsError` if a file
        already exists. On POSIX the open additionally passes ``O_NOFOLLOW``
        so the kernel refuses to overwrite or replace a leaf symlink, closing
        the obvious probe-then-open race for the file itself.
        """
        full_path = self._resolve_safe_path(path)
        await asyncio.to_thread(self._write_file_sync, full_path, content, overwrite)

    @staticmethod
    def _write_file_sync(full_path: Path, content: str, overwrite: bool) -> None:
        try:
            full_path.parent.mkdir(parents=True, exist_ok=True)
        except FileExistsError as exc:
            # ``mkdir(parents=True)`` reports FileExistsError when an existing
            # file blocks any parent segment. Surface the path type so callers
            # can distinguish this from an existing target file.
            parent_file = next(
                (
                    candidate
                    for candidate in (full_path.parent, *full_path.parent.parents)
                    if candidate.exists() and not candidate.is_dir()
                ),
                None,
            )
            if parent_file is not None:
                raise NotADirectoryError(f"Parent path is not a directory: {parent_file}") from exc
            raise
        except OSError as exc:
            # Windows reports an over-long absolute path as FileNotFoundError; name the
            # real cause before the caller reads it as a missing parent directory.
            _raise_if_path_too_long(exc, full_path.parent, limit=_WINDOWS_MAX_DIRECTORY_PATH_CHARS)
            raise
        encoded = content.encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT
        if overwrite:
            flags |= os.O_TRUNC
        else:
            flags |= os.O_EXCL
        # ``O_NOFOLLOW`` is POSIX-only; on Windows the lstat/reparse-point
        # detection in :meth:`_throw_if_contains_symlink` is the only line of
        # defence for the leaf segment.
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        flags |= nofollow
        try:
            fd = os.open(full_path, flags, 0o644)
        except OSError as exc:
            _raise_if_path_too_long(exc, full_path, limit=_WINDOWS_MAX_PATH_CHARS)
            # Windows reports PermissionError when opening a directory for
            # writing; POSIX exclusive creation can report FileExistsError.
            if isinstance(exc, (FileExistsError, PermissionError)) and full_path.is_dir():
                raise IsADirectoryError(f"Path is a directory: {full_path}") from exc
            if not overwrite and isinstance(exc, FileExistsError):
                raise
            # ``ELOOP`` (POSIX): the open refused because the leaf is a
            # symlink. Surface the same message as the static symlink probe so
            # the caller's exception-handling path is uniform.
            if nofollow and getattr(exc, "errno", None) == _ELOOP:
                raise ValueError("Invalid path: the resolved path contains a symbolic link or reparse point.") from exc
            raise
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)

    async def read(self, path: str) -> str | None:
        """Return the file content, or ``None`` if the file does not exist.

        Raises :class:`ValueError` if the file exists but its bytes are not
        valid UTF-8. Tooling that calls this on possibly-binary content should
        catch :class:`ValueError` and present the failure to the agent as a
        recoverable string response rather than a stack trace.
        """
        full_path = self._resolve_safe_path(path)
        return await asyncio.to_thread(self._read_file_sync, full_path)

    @staticmethod
    def _read_file_sync(full_path: Path) -> str | None:
        if not full_path.is_file():
            return None
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(full_path, os.O_RDONLY | nofollow)
        except OSError as exc:
            if nofollow and getattr(exc, "errno", None) == _ELOOP:
                raise ValueError("Invalid path: the resolved path contains a symbolic link or reparse point.") from exc
            raise
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read()
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"File '{full_path.name}' is not UTF-8 text and cannot be read.") from exc

    async def delete(self, path: str) -> bool:
        """Delete the file and return whether anything was removed."""
        full_path = self._resolve_safe_path(path)
        return await asyncio.to_thread(self._delete_file_sync, full_path)

    @classmethod
    def _delete_file_sync(cls, full_path: Path) -> bool:
        with cls._DELETE_LOCK:
            if not full_path.is_file():
                return False
            try:
                full_path.unlink()
            except FileNotFoundError:
                return False
        return True

    async def delete_directory(self, path: str) -> bool:
        """Delete the empty directory at ``path``.

        Returns ``True`` only when an empty directory was removed; a directory
        that is missing, is a file, or still holds entries returns ``False``
        instead of raising, matching :class:`InMemoryAgentFileStore`.
        """
        normalized = _normalize_relative_path(path, is_directory=True)
        if not normalized:
            # The empty path resolves to the configured store root, which is
            # not an explicitly created directory this method releases.
            return False
        full_path = self._resolve_safe_directory_path(normalized)
        return await asyncio.to_thread(self._delete_directory_sync, full_path)

    @staticmethod
    def _delete_directory_sync(full_path: Path) -> bool:
        try:
            full_path.rmdir()
        except OSError:
            # Missing path, a file, or a directory that still holds entries.
            return False
        return True

    async def list_children(self, directory: str = "") -> list[FileStoreEntry]:
        """Return the direct child files and subdirectories of ``directory``.

        Subdirectories are returned before files. Symlinked entries (and reparse
        points on Windows) are excluded so a listing cannot surface a path that
        escapes the root. An empty list is returned for a non-existent directory.
        """
        full_dir = self._resolve_safe_directory_path(directory)
        return await asyncio.to_thread(self._list_sync, full_dir)

    @staticmethod
    def _list_sync(full_dir: Path) -> list[FileStoreEntry]:
        if not full_dir.is_dir():
            return []
        directories: list[FileStoreEntry] = []
        files: list[FileStoreEntry] = []
        for entry in full_dir.iterdir():
            try:
                is_link = _is_link_or_reparse_point(entry)
            except OSError:
                # Fail closed when an entry cannot be inspected.
                continue
            if is_link:
                continue
            if entry.is_dir():
                directories.append(FileStoreEntry(entry.name, FileStoreEntry.DIRECTORY))
            elif entry.is_file():
                files.append(FileStoreEntry(entry.name, FileStoreEntry.FILE))
        return directories + files

    async def file_exists(self, path: str) -> bool:
        """Return whether the file exists."""
        full_path = self._resolve_safe_path(path)
        return await asyncio.to_thread(self._file_exists_sync, full_path)

    @staticmethod
    def _file_exists_sync(full_path: Path) -> bool:
        return full_path.is_file()

    async def search(
        self,
        directory: str,
        regex_pattern: str,
        glob_pattern: str | None = None,
        *,
        recursive: bool = False,
    ) -> list[FileSearchResult]:
        """Search file contents for ``regex_pattern`` matches.

        Files whose bytes are not valid UTF-8 are skipped (so a single binary
        file does not abort the whole directory search). Each skip is logged at
        ``WARNING`` level and a summary is logged at ``INFO`` so operators can
        tell the difference between "no matches" and "the corpus was largely
        not searchable". The glob and each result's ``file_name`` are the file's
        path relative to ``directory`` (forward slashes); when ``recursive`` is
        ``True`` all descendant files are searched, otherwise only the direct
        children.
        """
        full_dir = self._resolve_safe_directory_path(directory)
        search_pattern = _compile_search_regex(regex_pattern)
        return await _run_search_with_timeout(
            asyncio.to_thread(self._search_files_sync, full_dir, search_pattern, glob_pattern, recursive)
        )

    @staticmethod
    def _enumerate_search_files(full_dir: Path, recursive: bool) -> list[tuple[str, Path]]:
        """Enumerate ``(relative_name, path)`` for files to search under ``full_dir``.

        Symlinked files and symlinked directories (reparse points on Windows)
        are skipped so the search cannot read or descend outside the root.
        ``relative_name`` is the file's path relative to ``full_dir`` using
        forward slashes.
        """
        found: list[tuple[str, Path]] = []
        directories: list[Path] = [full_dir]
        while directories:
            current = directories.pop()
            for entry in current.iterdir():
                try:
                    is_link = _is_link_or_reparse_point(entry)
                except OSError:
                    # Fail closed when an entry cannot be inspected.
                    continue
                if is_link:
                    continue
                if entry.is_dir():
                    if recursive:
                        directories.append(entry)
                    continue
                if entry.is_file():
                    relative_name = entry.relative_to(full_dir).as_posix()
                    found.append((relative_name, entry))
        return found

    @staticmethod
    def _search_files_sync(
        full_dir: Path, search_pattern: _SearchPattern, glob_pattern: str | None, recursive: bool
    ) -> list[FileSearchResult]:
        if not full_dir.is_dir():
            return []
        results: list[FileSearchResult] = []
        skipped: list[str] = []
        for relative_name, entry in FileSystemAgentFileStore._enumerate_search_files(full_dir, recursive):
            if not _matches_glob(relative_name, glob_pattern):
                continue
            try:
                # Re-checked here, not only during enumeration: a candidate can be swapped for a
                # link in between. O_NOFOLLOW makes the read itself atomic where the platform has
                # it, and this narrows the window on Windows, where it does not exist.
                if _is_link_or_reparse_point(entry):
                    logger.warning("Skipping symlinked file during search: %s", entry)
                    skipped.append(relative_name)
                    continue
                # Read through the same no-follow reader the store's own read() uses; reopening
                # by path would follow a link and return content from outside the root.
                content_or_none = FileSystemAgentFileStore._read_file_sync(entry)
                if content_or_none is None:
                    continue
                file_content = content_or_none
            except (OSError, ValueError):
                # _read_file_sync raises ValueError for non-UTF-8 content and for a path that
                # became a symlink since enumeration, and OSError if it vanished. Skip the file
                # either way, so one bad entry cannot abort the whole directory search, and log
                # per file so operators can audit what was left out.
                logger.warning("Skipping unreadable file during search: %s", entry)
                skipped.append(relative_name)
                continue
            result = AgentFileStore.scan_content(relative_name, file_content, search_pattern)
            if result is not None:
                results.append(result)
        if skipped:
            logger.info(
                "Search under %s skipped %d unreadable file(s) (matched %d).",
                full_dir,
                len(skipped),
                len(results),
            )
        return results

    async def create_directory(self, path: str) -> None:
        """Ensure the directory at ``path`` exists, creating it if necessary."""
        full_path = self._resolve_safe_directory_path(path)
        await asyncio.to_thread(lambda: full_path.mkdir(parents=True, exist_ok=True))


class _WriteFileInput(BaseModel):
    """Input schema for ``file_access_write``."""

    file_name: Annotated[str, Field(description="Name (relative path) of the file to write.")]
    content: Annotated[str, Field(description="Full text content to write to the file.")]
    overwrite: Annotated[
        bool,
        Field(default=False, description="When true, replace an existing file; otherwise writing fails if it exists."),
    ] = False


class _ReadFileInput(BaseModel):
    """Input schema for ``file_access_read``."""

    file_name: Annotated[str, Field(description="Name (relative path) of the file to read.")]


class _ReadLinesInput(BaseModel):
    """Input schema for ``file_access_read_lines``."""

    file_name: Annotated[str, Field(description="Name (relative path) of the file to read.")]
    start_line: Annotated[int, Field(description="1-based line number to read from, inclusive.")]
    end_line: Annotated[
        int | None,
        Field(
            default=None,
            description=(
                "1-based line number to read to, inclusive. Omit to read to the end of the file; "
                "a value past the last line is clamped to it."
            ),
        ),
    ] = None


class _DeleteFileInput(BaseModel):
    """Input schema for ``file_access_delete``."""

    file_name: Annotated[str, Field(description="Name (relative path) of the file to delete.")]


class _ListInput(BaseModel):
    """Input schema for ``file_access_ls``."""

    directory: Annotated[
        str | None,
        Field(default=None, description="Relative directory to list; omit or pass empty to list the root."),
    ] = None
    glob_pattern: Annotated[
        str | None,
        Field(
            default=None,
            description='Optional glob (e.g. "*.md") matched against entry names to filter the listing.',
        ),
    ] = None


class _ReplaceInput(BaseModel):
    """Input schema for ``file_access_replace``."""

    file_name: Annotated[str, Field(description="Name (relative path) of the file to modify.")]
    old_string: Annotated[str, Field(description="Substring to find and replace.")]
    new_string: Annotated[str, Field(description="Replacement text.")]
    replace_all: Annotated[
        bool,
        Field(
            default=False,
            description="When true, replace every occurrence; when false, fail unless exactly one occurrence exists.",
        ),
    ] = False


class _LineEdit(BaseModel):
    """A single literal line replacement for ``file_access_replace_lines``."""

    line_number: Annotated[int, Field(description="1-based line number to replace.")]
    new_line: Annotated[
        str,
        Field(
            description=(
                "Literal replacement text for the line, including any trailing newline you want to keep "
                "(the editor does not add one). Set to an empty string to delete the line entirely, "
                "including its line break."
            )
        ),
    ]
    expected_line: Annotated[
        str | None,
        Field(
            default=None,
            description=(
                "Optional: the text you believe is currently on that line, as reported by "
                "`file_access_grep`, which may have the same configured prefix as the enclosing tool. "
                "Give the line's own text only: `file_access_read_lines`, with the same optional prefix, "
                "prefixes each line with its number and a tab, and that prefix is not part of the line. "
                "When supplied, the edit is rejected unless it matches, which catches an "
                "out-of-date line number or a file that changed since you looked. The trailing "
                "newline is ignored in the comparison."
            ),
        ),
    ] = None


class _ReplaceLinesInput(BaseModel):
    """Input schema for ``file_access_replace_lines``."""

    file_name: Annotated[str, Field(description="Name (relative path) of the file to modify.")]
    edits: Annotated[
        list[_LineEdit],
        Field(description="List of 1-based line numbers and their literal replacement text."),
    ]


class _SearchFilesInput(BaseModel):
    """Input schema for ``file_access_grep``."""

    regex_pattern: Annotated[
        str,
        Field(description="Case-insensitive regex matched against file contents; 256 characters or fewer."),
    ]
    glob_pattern: Annotated[
        str | None,
        Field(
            default=None,
            description='Optional glob to filter which files are searched (e.g. "*.md", "reports/*").',
        ),
    ] = None
    directory: Annotated[
        str | None,
        Field(default=None, description="Optional relative directory to search; omit or pass empty for the root."),
    ] = None


# Locks handed out by ``_store_write_lock``. Values are held weakly, so an entry lasts only while an
# edit holds or awaits its lock, and the map never grows with the number of paths ever edited.
_STORE_WRITE_LOCKS: weakref.WeakValueDictionary[tuple[int, asyncio.AbstractEventLoop, str], asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def _store_write_lock(store: AgentFileStore, folder: str) -> asyncio.Lock:
    """Return the lock that serializes edits of the files directly inside ``folder`` in ``store``.

    Mutating tools hold it across their read-modify-write. It belongs to the store
    instance rather than to one provider, so two providers sharing a store cannot both
    read a file before either writes it back and silently drop one of the edits.
    File-access tools lock the folder of the file they edit (see ``_parent_folder``) and
    file-memory tools lock their working folder, so the two kinds of provider also wait
    for each other when they edit the same file. Edits of different files in one folder
    therefore run one at a time.

    The folder name is folded to NFC and lowercased because a store can treat such
    spellings as one folder: :class:`InMemoryAgentFileStore` ignores case, and macOS
    file systems resolve the NFC and NFD forms of a name to one entry. Elsewhere two
    spellings merely share a lock.

    Locks are per event loop, because an :class:`asyncio.Lock` that has had a waiter on
    one loop raises when a caller has to wait for it on another. The key holds
    ``id(store)`` rather than the store, so a store need not be hashable (a default
    ``@dataclass`` is not) and is never kept alive by this map; the id cannot be reused
    while its lock is in use, because whoever holds or awaits the lock still references
    the store.

    The lock is process-local: other processes, and other store instances over the same
    backing storage, are not coordinated.
    """
    key = (id(store), asyncio.get_running_loop(), unicodedata.normalize("NFC", folder).lower())
    lock = _STORE_WRITE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _STORE_WRITE_LOCKS[key] = lock
    return lock


def _parent_folder(path: str) -> str:
    """Return the folder of a normalized store path (``""`` for a file at the root)."""
    return path.rpartition("/")[0]


@experimental(feature_id=ExperimentalFeature.HARNESS)
class FileAccessProvider(ContextProvider):
    """Context provider that gives an agent CRUD/search access to a shared file store.

    The provider exposes the following tools to the agent via the per-invocation
    :class:`~agent_framework.SessionContext`:

    - ``file_access_write`` — Write a file (refuses to overwrite by default).
    - ``file_access_read`` — Read the content of a file by name.
    - ``file_access_read_lines`` — Read a range of lines from a file by 1-based
      inclusive line number.
    - ``file_access_delete`` — Delete a file by name.
    - ``file_access_ls`` — List the direct child files and subdirectories of a
      directory, optionally filtered by a glob pattern.
    - ``file_access_grep`` — Recursively search file contents using a
      case-insensitive regex, optionally filtered by a glob pattern and base directory.
    - ``file_access_replace`` — Replace occurrences of a substring within a file.
    - ``file_access_replace_lines`` — Replace whole lines within a file.

    When ``disable_write_tools`` is set, only the read-only tools (``file_access_read``,
    ``file_access_read_lines``, ``file_access_ls``, ``file_access_grep``) are advertised.

    Unlike :class:`~agent_framework.FileMemoryProvider`, which provides memory
    isolated per session by default,
    :class:`FileAccessProvider` operates by default on a shared, persistent
    store whose contents are visible across sessions and agents. Pass
    ``session_scoped=True`` (with an optional explicit ``scope``) to confine
    tool operations to a workspace derived from the session id or scope
    instead. The store is passed in by the caller and should already be scoped
    to the desired folder or storage location.

    By default all tools require approval: each is registered with
    ``approval_mode="always_require"`` so the host must approve every file
    operation the model proposes. In the auto-invocation flow this means the
    model's calls to these tools are converted into
    ``function_approval_request`` items and the tool does **not** execute until
    the host supplies a matching ``function_approval_response``. Consumers that
    use the base agent directly must install
    :class:`~agent_framework.ToolApprovalMiddleware` (or use
    :func:`~agent_framework.create_harness_agent`, which wires it in by default)
    to drive that handshake; otherwise these tools never run.

    To run unattended you can disable approval at the source with
    ``disable_readonly_tool_approval`` (read, read_lines, ls, grep) and/or
    ``disable_write_tool_approval`` (write, delete, replace, replace_lines),
    which register the affected tools with ``approval_mode="never_require"``.
    Alternatively, keep approval on and supply one of the static auto-approval
    rules to :class:`~agent_framework.ToolApprovalMiddleware` via its
    ``auto_approval_rules``:

    - :meth:`read_only_tools_auto_approval_rule` — auto-approves only the
      read-only tools (read, read_lines, ls, grep), while still prompting for the tools that
      modify the store (write, delete, replace, replace_lines).
    - :meth:`all_tools_auto_approval_rule` — auto-approves every file-access
      tool, including the write tools.

    For example, to auto-approve only the read-only tools::

        create_harness_agent(
            chat_client,
            file_access_store=store,
            auto_approval_rules=[FileAccessProvider.read_only_tools_auto_approval_rule],
        )
    """

    #: Name of the tool that writes a file.
    WRITE_TOOL_NAME = "file_access_write"
    #: Name of the tool that reads a file.
    READ_TOOL_NAME = "file_access_read"
    #: Name of the tool that reads a range of lines from a file.
    READ_LINES_TOOL_NAME = "file_access_read_lines"
    #: Name of the tool that deletes a file.
    DELETE_TOOL_NAME = "file_access_delete"
    #: Name of the tool that lists the files and subdirectories of a directory.
    LS_TOOL_NAME = "file_access_ls"
    #: Name of the tool that searches file contents.
    GREP_TOOL_NAME = "file_access_grep"
    #: Name of the tool that replaces a substring in a file.
    REPLACE_TOOL_NAME = "file_access_replace"
    #: Name of the tool that replaces whole lines in a file.
    REPLACE_LINES_TOOL_NAME = "file_access_replace_lines"

    #: Names of the tools that only read from (never modify) the file store.
    _READ_ONLY_TOOL_NAMES: frozenset[str] = frozenset({
        READ_TOOL_NAME,
        READ_LINES_TOOL_NAME,
        LS_TOOL_NAME,
        GREP_TOOL_NAME,
    })

    #: Names of the tools that modify the file store.
    _WRITE_TOOL_NAMES: frozenset[str] = frozenset({
        WRITE_TOOL_NAME,
        DELETE_TOOL_NAME,
        REPLACE_TOOL_NAME,
        REPLACE_LINES_TOOL_NAME,
    })

    #: Names of all tools exposed by this provider.
    _ALL_TOOL_NAMES: frozenset[str] = _READ_ONLY_TOOL_NAMES | _WRITE_TOOL_NAMES

    def __init__(
        self,
        store: AgentFileStore,
        *,
        source_id: str = DEFAULT_FILE_ACCESS_SOURCE_ID,
        instructions: str | None = None,
        disable_write_tools: bool = False,
        disable_readonly_tool_approval: bool = False,
        disable_write_tool_approval: bool = False,
        session_scoped: bool = False,
        scope: str | None = None,
        tool_name_prefix: str | None = None,
    ) -> None:
        """Initialize the file access provider.

        Args:
            store: The file store implementation used for storage operations.
                The store should already be scoped to the desired folder or
                storage location.

        Keyword Args:
            source_id: Unique source ID for the provider.
            instructions: Optional instruction override. When ``None`` the
                default file-access instructions are used.
            disable_write_tools: When ``True``, only the read-only tools
                (``file_access_read``, ``file_access_read_lines``, ``file_access_ls``, ``file_access_grep``)
                are advertised; the write tools (``file_access_write``,
                ``file_access_delete``, ``file_access_replace``,
                ``file_access_replace_lines``) are hidden from the model.
            disable_readonly_tool_approval: When ``True``, the read-only tools
                (``file_access_read``, ``file_access_read_lines``, ``file_access_ls``, ``file_access_grep``)
                are registered with ``approval_mode="never_require"`` so they run
                without host approval. Defaults to ``False`` (approval required).
            disable_write_tool_approval: When ``True``, the write tools
                (``file_access_write``, ``file_access_delete``,
                ``file_access_replace``, ``file_access_replace_lines``) are
                registered with ``approval_mode="never_require"`` so they run
                without host approval. Defaults to ``False`` (approval required).
            session_scoped: When ``True``, tool operations are confined to a
                working folder derived from the active session id (or the
                explicit ``scope``), so files are isolated to that workspace:
                per session by default, or shared across sessions when an
                explicit ``scope`` is set. Defaults to ``False``, preserving
                the shared-store semantics. Passing a non-empty ``scope``
                also enables scoped mode.
            scope: The namespace that logically groups and isolates files
                (for example, a user or tenant id). A non-empty ``scope``
                enables scoped mode by itself; when ``None`` (the default)
                and ``session_scoped`` is ``True``, the active session's
                ``session_id`` is used. The value is treated as an opaque
                key rather than a path: it is mapped onto exactly one folder
                by :func:`~agent_framework._filesystem._storage_key_segment`.
            tool_name_prefix: Optional prefix for tool names to avoid collisions.
        """
        super().__init__(source_id)
        self.store = store
        self.instructions = instructions or (
            DEFAULT_FILE_ACCESS_INSTRUCTIONS.replace("file_access_", f"{tool_name_prefix}_file_access_")
            if tool_name_prefix
            else DEFAULT_FILE_ACCESS_INSTRUCTIONS
        )
        self.disable_write_tools = disable_write_tools
        self.disable_readonly_tool_approval = disable_readonly_tool_approval
        self.disable_write_tool_approval = disable_write_tool_approval
        self.session_scoped = session_scoped
        self.scope = scope
        self.tool_name_prefix = tool_name_prefix

    def _resolve_session_key(self, context: SessionContext) -> str:
        """Resolve the working folder key for session-scoped mode.

        Uses the configured ``scope`` when set, otherwise the session id. The
        value is an opaque namespace key, not a path: it is mapped to exactly
        one folder name by :func:`~agent_framework._filesystem._storage_key_segment`.
        That derivation is injective except for pathologically long values,
        which fall back to a collision-resistant digest. Two byte-distinct
        scopes or session ids therefore do not resolve to the same working
        folder, so a caller authorized for one of them cannot reach another's
        files. The derived segment is placed inside a fixed ``~access-``
        namespace directory, so a session-scoped file-access working folder
        can never collide with a file-memory working folder even when both
        providers share one store root and a literal-safe identifier.

        Raises:
            ValueError: When neither ``scope`` nor the session id yields a
                namespace. Without one there is nothing to isolate on, and
                falling back to the store root would expose every other
                session's files.
        """
        raw_scope = self.scope or context.session_id or ""
        if not raw_scope:
            raise ValueError(
                "FileAccessProvider session-scoped mode requires a scope: pass an explicit 'scope' or run with a "
                "session that has a 'session_id'. Without one, files cannot be isolated from other sessions."
            )
        segment = _storage_key_segment(raw_scope, encoded_prefix=_ENCODED_FILE_ACCESS_SESSION_PREFIX)
        return _combine_paths(_FILE_ACCESS_WORKSPACE_NAMESPACE, segment)

    @staticmethod
    def _is_local_tool_call(function_call: Content) -> bool:
        """Return whether a function call is a local (not hosted) tool call.

        Hosted-tool calls set ``hosted=True`` and are a separate server-scoped approval
        boundary that must be passed through untouched (see
        :func:`agent_framework._tools._is_hosted_tool_approval`), so any call that
        is hosted is rejected even if its name collides with a file-access tool name.
        This check does not identify which local tool the call targets: tools
        loaded from a directly connected MCP server are local tools too.
        """
        return not function_call.hosted

    @staticmethod
    def read_only_tools_auto_approval_rule(function_call: Content) -> bool:
        """Auto-approval rule that approves only the read-only file-access tools.

        The tools exposed by :class:`FileAccessProvider` always require approval.
        Pass this rule to :class:`~agent_framework.ToolApprovalMiddleware` (via
        ``auto_approval_rules``) to automatically approve the tools that read
        from the store (``file_access_read``, ``file_access_read_lines``,
        ``file_access_ls``, and ``file_access_grep``), while still prompting for
        the tools that modify it (``file_access_write``, ``file_access_delete``,
        ``file_access_replace``, and ``file_access_replace_lines``).

        Hosted-tool calls are never
        auto-approved, even when their name matches a file-access tool, so the
        rule stays scoped to local tool calls.

        .. warning::
            **Security — avoid tool-name collisions.** This rule approves local
            tool calls by tool name only (``file_access_read``,
            ``file_access_read_lines``, ``file_access_ls``, and
            ``file_access_grep``). Any other local tool registered under one of
            these names — for example a tool with a caller-configurable name such
            as the shell tool, or a tool loaded from a directly connected MCP
            server, which chooses its own tool names — may also be auto-approved,
            bypassing the human approval boundary. Ensure no other tool collides
            with these reserved names: set ``tool_name_prefix`` or
            ``allowed_tools`` on MCP tools, and pass this rule only to agents
            where this provider registers these tools under these names. When
            the provider sets ``tool_name_prefix``, use
            :meth:`get_read_only_tools_auto_approval_rule` instead.

        Args:
            function_call: The pending ``function_call`` content.

        Returns:
            ``True`` for read-only file-access tools, ``False`` otherwise so that
            subsequent rules continue to be evaluated.
        """
        return (
            FileAccessProvider._is_local_tool_call(function_call)
            and function_call.name in FileAccessProvider._READ_ONLY_TOOL_NAMES
        )

    @staticmethod
    def all_tools_auto_approval_rule(function_call: Content) -> bool:
        """Auto-approval rule that approves every file-access tool.

        The tools exposed by :class:`FileAccessProvider` always require approval.
        Pass this rule to :class:`~agent_framework.ToolApprovalMiddleware` (via
        ``auto_approval_rules``) to automatically approve every file-access tool,
        including the tools that modify the store (``file_access_write``,
        ``file_access_delete``, ``file_access_replace``, and
        ``file_access_replace_lines``).

        Hosted-tool calls are never
        auto-approved, even when their name matches a file-access tool, so the
        rule stays scoped to local tool calls.

        .. warning::
            **Security — avoid tool-name collisions.** This rule approves local
            tool calls by tool name only (``file_access_write``,
            ``file_access_read``, ``file_access_read_lines``,
            ``file_access_delete``, ``file_access_ls``, ``file_access_grep``,
            ``file_access_replace``, and ``file_access_replace_lines``). Any
            other local tool registered under one of these names — for example a
            tool with a caller-configurable name such as the shell tool, or a
            tool loaded from a directly connected MCP server, which chooses its
            own tool names — may also be auto-approved, bypassing the human
            approval boundary. Ensure no other tool collides with these reserved
            names: set ``tool_name_prefix`` or ``allowed_tools`` on MCP tools,
            and pass this rule only to agents where this provider registers
            these tools under these names (``disable_write_tools=True``
            registers no write tools). When the provider sets
            ``tool_name_prefix``, use :meth:`get_all_tools_auto_approval_rule`
            instead.

        Args:
            function_call: The pending ``function_call`` content.

        Returns:
            ``True`` for any file-access tool, ``False`` otherwise so that
            subsequent rules continue to be evaluated.
        """
        return (
            FileAccessProvider._is_local_tool_call(function_call)
            and function_call.name in FileAccessProvider._ALL_TOOL_NAMES
        )

    def _prefixed_tool_name(self, name: str) -> str:
        return f"{self.tool_name_prefix}_{name}" if self.tool_name_prefix else name

    def get_read_only_tools_auto_approval_rule(self) -> Callable[[Content], bool]:
        """Create an auto-approval rule for this provider's read-only tool names.

        The rule matches local tool calls by tool name only. See the name-collision
        warning on :meth:`read_only_tools_auto_approval_rule`.
        """
        tool_names = frozenset(self._prefixed_tool_name(name) for name in self._READ_ONLY_TOOL_NAMES)

        def rule(function_call: Content) -> bool:
            return self._is_local_tool_call(function_call) and function_call.name in tool_names

        return rule

    def get_all_tools_auto_approval_rule(self) -> Callable[[Content], bool]:
        """Create an auto-approval rule for all of this provider's tool names.

        The rule matches local tool calls by tool name only. See the name-collision
        warning on :meth:`all_tools_auto_approval_rule`.
        """
        tool_names = frozenset(self._prefixed_tool_name(name) for name in self._ALL_TOOL_NAMES)

        def rule(function_call: Content) -> bool:
            return self._is_local_tool_call(function_call) and function_call.name in tool_names

        return rule

    async def before_run(
        self,
        *,
        agent: Any,
        session: AgentSession,
        context: SessionContext,
        state: dict[str, Any],
    ) -> None:
        """Inject file-access tools and instructions before the model runs."""
        mark_feature_used(FeatureIndex.CORE_FILE_ACCESS_PROVIDER)
        readonly_approval: ApprovalMode = "never_require" if self.disable_readonly_tool_approval else "always_require"
        write_approval: ApprovalMode = "never_require" if self.disable_write_tool_approval else "always_require"

        session_key = self._resolve_session_key(context) if (self.session_scoped or bool(self.scope)) else ""
        if session_key:
            logger.debug("Session-scoped file access using working folder %r.", session_key)
            await self.store.create_directory(session_key)

        def _session_path(relative_path: str) -> str:
            return _combine_paths(session_key, relative_path)

        instructions = self.instructions
        if session_key:
            instructions += _SESSION_SCOPED_INSTRUCTIONS_SUFFIX

        @tool(
            name=self._prefixed_tool_name(FileAccessProvider.WRITE_TOOL_NAME),
            schema=_WriteFileInput,
            approval_mode=write_approval,
        )
        async def file_access_write(file_name: str, content: str, overwrite: bool = False) -> str:
            """Write a file with the given name and content. By default, does not overwrite an existing file unless overwrite is set to true."""  # ruff:ignore[line-too-long]
            try:
                normalized = _normalize_relative_path(file_name)
                store_path = _session_path(normalized)
                # Every mutating tool takes the lock of the file's folder, which all providers
                # on the store share, so a write cannot land between another edit's read and write.
                async with _store_write_lock(self.store, _parent_folder(store_path)):
                    await self.store.write(store_path, content, overwrite=overwrite)
            except NotADirectoryError:
                return f"Could not write file '{file_name}': a parent path is already a file. Choose a different path."
            except IsADirectoryError:
                return (
                    f"Could not write file '{file_name}': this path is already a directory. "
                    "Choose a different file name."
                )
            except FileExistsError:
                return f"File '{file_name}' already exists. To replace it, write again with overwrite set to true."
            except ValueError as exc:
                return f"Could not write file '{file_name}': {exc}"
            except OSError as exc:
                return f"Could not write file '{file_name}': {exc.strerror or exc}"
            return f"File '{file_name}' written."

        @tool(
            name=self._prefixed_tool_name(FileAccessProvider.READ_TOOL_NAME),
            schema=_ReadFileInput,
            approval_mode=readonly_approval,
        )
        async def file_access_read(file_name: str) -> str:
            r"""Read the content of a file by name. Returns the file content or a message indicating the file could not be read. Line numbers count lines split on \n only: a lone \r never starts a new line, each line keeps its own terminator, and content ending in a newline has a final empty line."""  # ruff:ignore[line-too-long]
            try:
                normalized = _normalize_relative_path(file_name)
                content = await self.store.read(_session_path(normalized))
            except ValueError as exc:
                return f"Could not read file '{file_name}': {exc}"
            except OSError as exc:
                return f"Could not read file '{file_name}': {exc.strerror or exc}"
            return content if content is not None else f"File '{file_name}' not found."

        @tool(
            name=self._prefixed_tool_name(FileAccessProvider.READ_LINES_TOOL_NAME),
            schema=_ReadLinesInput,
            approval_mode=readonly_approval,
        )
        async def file_access_read_lines(file_name: str, start_line: int, end_line: int | None = None) -> str:
            r"""Read part of a file by 1-based inclusive line number; omit end_line to read to the end of the file, and an end_line past the last line is clamped. Each line is prefixed with its number and a tab; everything after that tab is verbatim, including the line's own terminator, so it can be reused as a `new_line` value by `file_access_replace_lines`, which may have the same configured prefix as this tool. Line numbers count lines split on \n only: a lone \r never starts a new line, each line keeps its own terminator, and content ending in a newline has a final empty line."""  # ruff:ignore[line-too-long]
            try:
                normalized = _normalize_relative_path(file_name)
                content = await self.store.read(_session_path(normalized))
                if content is None:
                    return f"File '{file_name}' not found."
                sliced = _slice_lines(content, start_line, end_line)
            except ValueError as exc:
                return f"Could not read lines from file '{file_name}': {exc}"
            except OSError as exc:
                return f"Could not read lines from file '{file_name}': {exc.strerror or exc}"
            # Each line keeps its terminator, so it doubles as the row separator.
            return "".join(f"{number}\t{line}" for number, line in enumerate(sliced, start_line))

        @tool(
            name=self._prefixed_tool_name(FileAccessProvider.DELETE_TOOL_NAME),
            schema=_DeleteFileInput,
            approval_mode=write_approval,
        )
        async def file_access_delete(file_name: str) -> str:
            """Delete a file by name."""
            try:
                normalized = _normalize_relative_path(file_name)
                store_path = _session_path(normalized)
                async with _store_write_lock(self.store, _parent_folder(store_path)):
                    deleted = await self.store.delete(store_path)
            except ValueError as exc:
                return f"Could not delete file '{file_name}': {exc}"
            except OSError as exc:
                return f"Could not delete file '{file_name}': {exc.strerror or exc}"
            return f"File '{file_name}' deleted." if deleted else f"File '{file_name}' not found."

        @tool(
            name=self._prefixed_tool_name(FileAccessProvider.LS_TOOL_NAME),
            schema=_ListInput,
            approval_mode=readonly_approval,
        )
        async def file_access_ls(
            directory: str | None = None,
            glob_pattern: str | None = None,
        ) -> list[dict[str, str]] | str:
            """List the direct child files and subdirectories of a directory. Omit ``directory`` (or pass an empty string) to list the root. To enumerate a subdirectory, pass its relative path, for example ``"reports"`` or ``"reports/2024"``. Optionally filter entries with a ``glob_pattern`` (e.g. ``"*.md"``). Subdirectories are listed before files, and each entry is ``{"name": <name>, "type": "file"|"directory"}``."""  # ruff:ignore[line-too-long]
            target = directory if directory and directory.strip() else ""
            try:
                if session_key:
                    normalized_target = _normalize_relative_path(target, is_directory=True) if target else ""
                    store_target = _session_path(normalized_target) if normalized_target else session_key
                else:
                    store_target = target
                listed = await self.store.list_children(store_target)
            except ValueError as exc:
                return f"Could not list directory '{directory or ''}': {exc}"
            except OSError as exc:
                return f"Could not list directory '{directory or ''}': {exc.strerror or exc}"
            return [
                {"name": entry.name, "type": entry.type} for entry in listed if _matches_glob(entry.name, glob_pattern)
            ]

        @tool(
            name=self._prefixed_tool_name(FileAccessProvider.REPLACE_TOOL_NAME),
            schema=_ReplaceInput,
            approval_mode=write_approval,
        )
        async def file_access_replace(
            file_name: str,
            old_string: str,
            new_string: str,
            replace_all: bool = False,
        ) -> str:
            """Replace occurrences of old_string with new_string in a file. Fails if old_string is not found, or if it occurs more than once and replace_all is false. Returns the number of occurrences replaced."""  # ruff:ignore[line-too-long]
            try:
                normalized = _normalize_relative_path(file_name)
                store_path = _session_path(normalized)
                async with _store_write_lock(self.store, _parent_folder(store_path)):
                    content = await self.store.read(store_path)
                    if content is None:
                        return f"File '{file_name}' not found."
                    new_content, count = _apply_replace(content, old_string, new_string, replace_all)
                    await self.store.write(store_path, new_content, overwrite=True)
            except ValueError as exc:
                return f"Could not replace in file '{file_name}': {exc}"
            except OSError as exc:
                return f"Could not replace in file '{file_name}': {exc.strerror or exc}"
            return f"Replaced {count} occurrence(s) in '{file_name}'."

        @tool(
            name=self._prefixed_tool_name(FileAccessProvider.REPLACE_LINES_TOOL_NAME),
            schema=_ReplaceLinesInput,
            approval_mode=write_approval,
        )
        async def file_access_replace_lines(file_name: str, edits: list[_LineEdit]) -> str:
            r"""Replace lines in a file. Provide a list of edits, each with a 1-based line_number and a literal new_line (include your own trailing newline); an empty new_line deletes the line, including its line break. Fails on out-of-range or duplicate line numbers. Line numbers count lines split on \n only: a lone \r never starts a new line, each line keeps its own terminator, and content ending in a newline has a final empty line."""  # ruff:ignore[line-too-long]
            try:
                normalized = _normalize_relative_path(file_name)
                store_path = _session_path(normalized)
                async with _store_write_lock(self.store, _parent_folder(store_path)):
                    content = await self.store.read(store_path)
                    if content is None:
                        return f"File '{file_name}' not found."
                    new_content = _apply_replace_lines(content, _line_edits(edits))
                    await self.store.write(store_path, new_content, overwrite=True)
            except ValueError as exc:
                return f"Could not edit file '{file_name}': {exc}"
            except OSError as exc:
                return f"Could not edit file '{file_name}': {exc.strerror or exc}"
            return f"Replaced {len(edits)} line(s) in '{file_name}'."

        @tool(
            name=self._prefixed_tool_name(FileAccessProvider.GREP_TOOL_NAME),
            schema=_SearchFilesInput,
            approval_mode=readonly_approval,
        )
        async def file_access_grep(
            regex_pattern: str,
            glob_pattern: str | None = None,
            directory: str | None = None,
        ) -> list[dict[str, Any]] | str:
            r"""Search the contents of files in the store using a case-insensitive regular expression.

            The search runs recursively across all subdirectories. Optionally restrict the search to a
            ``directory`` (relative path), and filter which files to search using a glob ``glob_pattern``
            matched against each file's path relative to that directory.
            The glob uses fnmatch semantics where ``*`` matches any characters including ``/``: use
            ``"*.md"`` to match markdown files at any depth,
            or ``"reports/*"`` to restrict the search to the ``reports`` subtree.
            Leave empty or omit to search all files.
            Returns matching results whose file_name values are paths relative to the store root
            (directly usable with `file_access_read`, which may have the same configured prefix as this tool),
            along with snippets and matching lines with line numbers.
            Stores are expected to report each matching line verbatim, including its own line
            terminator, so it can normally be reused as a `new_line` value by `file_access_replace_lines`
            with the same optional prefix; a custom store may not, so prefer `file_access_read_lines`
            with the same optional prefix when the exact text matters.
            Line numbers count lines split on \n only, with a final empty line when content ends in a
            newline.
            The regex_pattern must be 256 characters or fewer.
            """
            glob_filter = glob_pattern if glob_pattern and glob_pattern.strip() else None
            target = directory if directory and directory.strip() else ""
            try:
                if session_key:
                    normalized_target = _normalize_relative_path(target, is_directory=True) if target else ""
                    store_target = _session_path(normalized_target) if normalized_target else session_key
                else:
                    normalized_target = target
                    store_target = target
                results = await self.store.search(store_target, regex_pattern, glob_filter, recursive=True)
            except ValueError as exc:
                return f"Could not search files: {exc}"
            except OSError as exc:
                return f"Could not search files: {exc.strerror or exc}"
            # ``store.search`` returns ``file_name`` relative to ``target``; re-root it to the store
            # root so the names compose directly with file_access_read/replace/delete.
            prefix = normalized_target.strip("/")
            output: list[dict[str, Any]] = []
            for result in results:
                entry = result.to_dict()
                if prefix:
                    entry["file_name"] = f"{prefix}/{entry['file_name']}"
                output.append(entry)
            return output

        context.extend_instructions(self.source_id, [instructions])
        tools = [file_access_read, file_access_read_lines, file_access_ls, file_access_grep]
        if not self.disable_write_tools:
            tools.extend([file_access_write, file_access_delete, file_access_replace, file_access_replace_lines])
        context.extend_tools(self.source_id, tools)


__all__ = [
    "DEFAULT_FILE_ACCESS_INSTRUCTIONS",
    "DEFAULT_FILE_ACCESS_SOURCE_ID",
    "AgentFileStore",
    "FileAccessProvider",
    "FileSearchMatch",
    "FileSearchResult",
    "FileStoreEntry",
    "FileSystemAgentFileStore",
    "InMemoryAgentFileStore",
]
