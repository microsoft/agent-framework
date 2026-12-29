# Copyright (c) Microsoft. All rights reserved.

"""Helpers for LocalShellTool tests."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from agent_framework_tools.shell import ShellResult, _session
from agent_framework_tools.shell._session import ShellSession


class SimulatedWindowsPowerShell(ShellSession):
    """Run Windows PowerShell cleanup paths against a real POSIX subprocess."""

    async def start(self) -> None:
        is_pwsh = self._is_pwsh
        self._is_pwsh = False
        try:
            await super().start()
        finally:
            self._is_pwsh = is_pwsh

    def _build_script(self, command: str, sentinel: str) -> str:
        if command == "hang":
            return "printf 'before-timeout\\n'; while :; do sleep 0.05; done\n"
        if command == "overflow":
            return "printf 'before-timeout\\n'; while :; do printf tick; done\n"
        is_pwsh = self._is_pwsh
        self._is_pwsh = False
        try:
            return super()._build_script(command, sentinel)
        finally:
            self._is_pwsh = is_pwsh

    async def _interrupt_current_command(self) -> None:
        raise AssertionError("Windows PowerShell timeouts must not send CTRL_BREAK_EVENT")

    async def _run_locked(
        self,
        command: str,
        *,
        timeout: float | None,
        max_stdout_bytes: int | None = None,
        drain_stderr: bool = True,
    ) -> ShellResult:
        windows = patch.object(_session, "sys", SimpleNamespace(platform="win32"))
        with windows if command in {"hang", "overflow"} else nullcontext():
            return await super()._run_locked(
                command, timeout=timeout, max_stdout_bytes=max_stdout_bytes, drain_stderr=drain_stderr
            )
