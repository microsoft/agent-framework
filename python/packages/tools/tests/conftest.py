# Copyright (c) Microsoft. All rights reserved.

"""Shared fixtures for the shell tool tests."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest

from agent_framework_tools.shell import LocalShellTool

_TESTS_DIR = str(Path(__file__).parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)


@pytest.fixture
def shell_records(caplog: pytest.LogCaptureFixture) -> Iterator[Callable[[str], list[Any]]]:
    logger = "agent_framework.tools.shell"

    def records(message: str) -> list[Any]:
        return [record for record in caplog.records if record.name == logger and record.getMessage() == message]

    with caplog.at_level(logging.INFO, logger=logger):
        yield records


@pytest.fixture
def stateless_tool() -> Callable[..., LocalShellTool]:
    def create(**kwargs: Any) -> LocalShellTool:
        return LocalShellTool(mode="stateless", approval_mode="never_require", acknowledge_unsafe=True, **kwargs)

    return create


@pytest.fixture
def fake_windows_host(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, Iterable[str]], None]:
    """Return a factory that makes the process look like a Windows host.

    Each call sets ``sys.platform`` and ``PATH``, and makes ``os.path.isfile`` report only the given files. A
    later call replaces the files of an earlier call. The host file system is never consulted, so a real
    installation directory cannot change the result. No file is created and no executable is started, so tests
    that use it behave the same on every platform.
    """

    def configure(path_env: str, files: Iterable[str]) -> None:
        known = frozenset(files)

        def isfile(candidate: str | os.PathLike[str]) -> bool:
            return os.fspath(candidate) in known

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("PATH", path_env)
        monkeypatch.setattr(os.path, "isfile", isfile)

    return configure
