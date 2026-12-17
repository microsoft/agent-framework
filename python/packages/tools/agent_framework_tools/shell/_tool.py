# Copyright (c) Microsoft. All rights reserved.

"""High-level :class:`LocalShellTool` facade."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from typing import Literal

from agent_framework import FunctionTool, tool
from agent_framework._telemetry import mark_feature_used
from agent_framework._tools import SHELL_TOOL_KIND_VALUE

from .._feature_usage import FeatureIndex
from ._executor import run_stateless
from ._policy import ShellPolicy, ShellRequest
from ._resolve import is_powershell, resolve_shell, restrict_executable_search
from ._session import ShellSession
from ._truncate import _validate_output_limit  # pyright: ignore[reportPrivateUsage] - shared limit validation
from ._types import (
    ShellCommandError,
    ShellMode,
    ShellResult,
    _parse_shell_result,  # pyright: ignore[reportPrivateUsage]
    _shell_result_to_text,  # pyright: ignore[reportPrivateUsage]
)

logger = logging.getLogger(__name__)
_shell_logger = logging.getLogger("agent_framework.tools.shell")


def _quote_posix(value: str) -> str:
    r"""Return ``value`` wrapped in POSIX single quotes.

    Single-quoted strings have no interpolation in POSIX shells. Embedded
    single quotes are handled by closing the quote, inserting an escaped
    quote, and reopening: ``a'b`` becomes ``'a'\''b'``.
    """
    return "'" + value.replace("'", "'\\''") + "'"


def _quote_powershell(value: str) -> str:
    """Return ``value`` wrapped in PowerShell single quotes.

    Single-quoted strings in PowerShell are literal — ``$`` and ``"`` carry
    no special meaning. Embedded single quotes are doubled (``''``).
    """
    return "'" + value.replace("'", "''") + "'"


_PERSISTENT_DESCRIPTION = (
    "Execute a single shell command on the local machine and return its "
    "stdout, stderr, and exit code. Commands run in a persistent session so "
    "`cd` and environment variables from previous calls are preserved. "
    "Approval is required by default."
)

_STATELESS_DESCRIPTION = (
    "Execute a single shell command on the local machine and return its "
    "stdout, stderr, and exit code. Each command runs in a fresh subprocess, "
    "so `cd` and environment variables do not persist between calls. "
    "Approval is required by default."
)


def _default_description(mode: ShellMode) -> str:
    return _PERSISTENT_DESCRIPTION if mode == "persistent" else _STATELESS_DESCRIPTION


class LocalShellTool:
    """Cross-OS local shell tool that plugs into any agent-framework chat client.

    Typical use::

        shell = LocalShellTool()
        agent = Agent(
            client=client,
            tools=[client.get_shell_tool(func=shell.as_function())],
        )

    Or as an async context manager (recommended in persistent mode so the
    session is cleaned up on exit)::

        async with LocalShellTool() as shell:
            ...

    **Single-session ownership.** A persistent-mode :class:`LocalShellTool`
    is owned by a single conversation / agent session — i.e. one user.
    The backing shell process carries mutable state (cwd, exported
    variables, shell history, background jobs) that every subsequent
    command can observe, and a single stdin/stdout pipe serializes every
    call. Do not share one instance across users, tenants, or concurrent
    conversations: state leaks between them and commands queue behind
    each other. Create one tool per session, close it (or use ``async
    with``) when the session ends. If a shared instance is genuinely
    required, construct with ``mode="stateless"`` so each call spawns a
    fresh subprocess.

    Args:
        mode: ``"persistent"`` (default) keeps a single long-lived shell
            subprocess so ``cd`` / ``export`` carry across calls.
            ``"stateless"`` spawns a fresh subprocess per call.
        shell: Optional shell argv override. String values are tokenised.
            When omitted, the platform default is used (``pwsh`` or
            ``powershell`` on Windows, ``bash`` or ``sh`` on Unix). May also
            be overridden via the ``AGENT_FRAMEWORK_SHELL`` env var. On
            Windows, a bare executable name (the default or an override) is
            looked up only in the fully qualified entries of ``PATH``; the
            current directory is never searched. Pass an absolute path to
            select a specific executable.
        workdir: Working directory for commands. Defaults to the current
            working directory. This is only where commands start; it does
            not limit which files a command can reach. In persistent mode,
            each command starts here again unless
            ``disable_workdir_reset_on_each_call=True`` — see that argument.
        disable_workdir_reset_on_each_call: When ``False`` (default), each
            command in persistent mode is prefixed with a ``cd`` back into
            ``workdir``, so a ``cd`` in one call does not carry over to the
            next. Set to ``True`` to let a ``cd`` carry over to later calls.
            The reset only happens when ``workdir`` is set explicitly. This
            argument has no effect in stateless mode, where every command
            already starts in ``workdir``.

            **The reset does not restrict file access.** It only sets where a
            command starts. A command can still change directory or use
            absolute paths within the same call: ``cd /tmp && rm -rf .``
            touches ``/tmp``, and ``cat /etc/passwd`` reads a file outside
            ``workdir``. :class:`ShellPolicy` only filters command text; it
            does not restrict file access either. To limit what commands can
            reach, use an executor with separately enforced isolation and
            restricted permissions, such as :class:`DockerShellTool`.
        env: Seed environment. In stateless mode this replaces the child's
            environment unless ``clean_env=False``. In persistent mode the
            variables are exported before the session is used.
        clean_env: When ``True``, do **not** inherit ``os.environ``; only
            the variables supplied in ``env`` are visible to commands.

            In every case, empty and relative ``PATH`` entries are removed
            from the shell's environment so commands are never looked up in
            the current directory. On Windows
            ``NoDefaultCurrentDirectoryInExePath=1`` is also set, so
            ``cmd.exe`` runs a program from the working directory only when
            the command includes its relative path. On Linux and macOS a
            :class:`ValueError` is raised when no full directory path is left
            in ``PATH`` (for example ``clean_env=True`` without a ``PATH`` in
            ``env``), because an empty or missing ``PATH`` would search the
            current directory.
        policy: Policy applied before approval. Defaults to an empty
            :class:`ShellPolicy()` which allows every command; supply
            explicit ``denylist``/``allowlist`` patterns to filter. The
            policy is a UX pre-filter, not a security boundary — approval
            gating + sandbox tier are the real defenses.
        timeout: Per-command timeout in seconds. ``None`` disables. Default
            30 s.
        max_stdout_bytes: Positive retained byte allowance for normal output.
            Default 64 KiB, plus bounded capture overhead.
            Truncation notices and UTF-8 replacement may enlarge returned text.
        max_stderr_bytes: Positive retained byte allowance for error output.
            Default 64 KiB, independent of ``max_stdout_bytes``.
            Truncation notices and UTF-8 replacement may enlarge returned text.
        approval_mode: ``"always_require"`` (default) or ``"never_require"``.
            Controls the ``FunctionTool.approval_mode`` on the returned
            function, which the framework uses to gate execution via
            ``user_input_requests``. **Approval is the actual security
            boundary of this tool** — disabling it requires
            ``acknowledge_unsafe=True``.
        acknowledge_unsafe: Required to be ``True`` if you set
            ``approval_mode="never_require"``. ``ShellPolicy`` is a UX
            pre-filter, not a security boundary; without approval the tool
            will execute any command the model emits.
        on_command: Optional audit hook called with the command string for
            every command that passes policy. Use for logging / telemetry.

    Logging:
        :meth:`run` emits structured records at ``INFO`` level through the
        standard ``logging.getLogger("agent_framework.tools.shell")`` logger.
        The fields are set through ``extra``, so they are attributes on each
        :class:`logging.LogRecord`. Add a handler or filter to that logger to
        collect or forward them.

        * ``shell.policy`` — for every command, before it runs:
          ``policy_decision`` (``"allow"`` or ``"deny"``) and
          ``denial_reason`` (``"policy_denied"`` when denied, ``None`` when allowed).
        * ``shell.execution`` — for every allowed command, after it finishes:
          ``outcome`` (``"success"``, ``"failure"`` for a non-zero exit code,
          ``"timeout"``, ``"exception"``, or ``"cancelled"``), ``exit_code``,
          ``timed_out``, ``duration_ms``, ``error_type`` (exception class name,
          or ``None``), and ``workdir``.

        ``workdir`` is the directory where the command started. In stateless
        mode it is the resolved ``workdir`` or the process working directory.
        In persistent mode the tool checks the shell's current directory or
        verifies the per-call reset target just before the command runs. This
        adds one short probe per call and only happens when the logger is
        enabled for ``INFO``. If the directory cannot be verified, ``workdir``
        is ``None``.

        The command text, output, and detailed policy reason are not included
        in these records. Use ``on_command`` if you need the command text.
        Exceptions and cancellation are logged and then re-raised unchanged.
    """

    def __init__(
        self,
        *,
        mode: ShellMode = "persistent",
        shell: str | Sequence[str] | None = None,
        workdir: str | os.PathLike[str] | None = None,
        disable_workdir_reset_on_each_call: bool = False,
        env: Mapping[str, str] | None = None,
        clean_env: bool = False,
        policy: ShellPolicy | None = None,
        timeout: float | None = 30.0,
        max_stdout_bytes: int = 64 * 1024,
        max_stderr_bytes: int = 64 * 1024,
        approval_mode: Literal["always_require", "never_require"] = "always_require",
        acknowledge_unsafe: bool = False,
        on_command: Callable[[str], None] | None = None,
    ) -> None:
        _validate_output_limit(max_stdout_bytes, name="max_stdout_bytes")
        _validate_output_limit(max_stderr_bytes, name="max_stderr_bytes")
        if mode not in ("persistent", "stateless"):
            raise ValueError(f"mode must be 'persistent' or 'stateless', got {mode!r}")
        if approval_mode == "never_require" and not acknowledge_unsafe:
            raise ValueError(
                "Setting approval_mode='never_require' disables the only built-in "
                "security boundary of LocalShellTool. If you understand the risk "
                "(arbitrary commands run on the host with the agent's privileges; "
                "ShellPolicy is a UX pre-filter, not a defense), pass "
                "acknowledge_unsafe=True. For untrusted input prefer a "
                "sandboxed executor (e.g. DockerShellTool or HyperlightCodeActProvider)."
            )
        self._mode: ShellMode = mode
        self._shell_override = shell
        self._workdir: str | None = os.fspath(workdir) if workdir is not None else None
        self._reset_workdir_each_call = not disable_workdir_reset_on_each_call
        self._policy = policy or ShellPolicy()
        self._timeout = timeout
        self._max_stdout_bytes = max_stdout_bytes
        self._max_stderr_bytes = max_stderr_bytes
        self._approval_mode: Literal["always_require", "never_require"] = approval_mode
        self._on_command = on_command

        self._env_overrides = dict(env or {})
        self._clean_env = clean_env
        # Check PATH now so a bad configuration fails here; the environment used to start a shell is
        # rebuilt at launch so later changes to os.environ are still inherited.
        self._launch_env()

        self._interactive_argv = resolve_shell(self._shell_override, interactive=True)
        self._stateless_argv = resolve_shell(self._shell_override, interactive=False)
        self._session: ShellSession | None = None
        self._session_lock: asyncio.Lock | None = None

    def _get_session_lock(self) -> asyncio.Lock:
        # Lazily create in the running loop so construction outside a loop is fine.
        if self._session_lock is None:
            self._session_lock = asyncio.Lock()
        return self._session_lock

    # ------------------------------------------------------------------ lifecycle

    def _launch_env(self) -> dict[str, str]:
        """Build the environment for a new shell process, with ``PATH`` restricted to full directory paths."""
        base = {} if self._clean_env else dict(os.environ)
        return restrict_executable_search({**base, **self._env_overrides})

    async def start(self) -> None:
        """Eagerly spawn the persistent session (no-op in stateless mode)."""
        if self._mode != "persistent":
            return
        async with self._get_session_lock():
            if self._session is None:
                self._session = ShellSession(
                    self._interactive_argv,
                    workdir=self._workdir,
                    env=self._launch_env(),
                    max_stdout_bytes=self._max_stdout_bytes,
                    max_stderr_bytes=self._max_stderr_bytes,
                )
            await self._session.start()

    async def close(self) -> None:
        """Terminate the persistent session if any."""
        async with self._get_session_lock():
            if self._session is not None:
                try:
                    await self._session.close()
                finally:
                    self._session = None

    async def __aenter__(self) -> LocalShellTool:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    # ------------------------------------------------------------------ core run

    async def run(self, command: str, *, timeout: float | None = None) -> ShellResult:
        """Execute ``command`` directly and return its :class:`ShellResult`.

        Applies policy and the audit hook, but **not** approval (that is
        handled by the framework when this tool is wrapped via
        :meth:`as_function`).

        Args:
            command: The shell command to execute.
            timeout: Optional per-call timeout in seconds that overrides
                the tool's configured default. When ``None``, the tool's
                ``timeout`` setting is used. The timeout is enforced
                inside the executor (the subprocess is killed / the
                persistent session tears down the command on timeout)
                so callers do not need to wrap this call in
                :func:`asyncio.wait_for`.
        """
        mark_feature_used(FeatureIndex.TOOLS_SHELL)
        request = ShellRequest(command=command, workdir=self._workdir)
        decision = self._policy.evaluate(request)
        _shell_logger.info(
            "shell.policy",
            extra={
                "policy_decision": decision.decision,
                "denial_reason": "policy_denied" if decision.decision == "deny" else None,
            },
        )
        if decision.decision == "deny":
            raise ShellCommandError(f"Command rejected by policy: {decision.reason}")
        if self._on_command is not None:
            try:
                self._on_command(command)
            except Exception:
                logger.exception("on_command hook raised")

        effective_timeout = self._timeout if timeout is None else timeout
        log_execution = _shell_logger.isEnabledFor(logging.INFO)
        workdir: str | None = None
        result: ShellResult | None = None
        outcome = "exception"
        error_type: str | None = None

        def record_workdir(path: str) -> None:
            nonlocal workdir
            workdir = path

        try:
            if self._mode == "persistent":
                if self._session is None:
                    await self.start()
                if self._session is None:
                    raise RuntimeError("LocalShellTool session failed to start")
                effective = self._maybe_reset_workdir(command)
                if log_execution:
                    result = await self._session._run_with_workdir(  # pyright: ignore[reportPrivateUsage]
                        effective,
                        timeout=effective_timeout,
                        on_workdir=record_workdir,
                        workdir_probe=self._reset_workdir_probe(),
                    )
                else:
                    result = await self._session.run(effective, timeout=effective_timeout)
            else:
                if log_execution:
                    workdir = self._stateless_workdir()
                result = await run_stateless(
                    self._stateless_argv,
                    command,
                    workdir=self._workdir,
                    env=self._launch_env(),
                    timeout=effective_timeout,
                    max_stdout_bytes=self._max_stdout_bytes,
                    max_stderr_bytes=self._max_stderr_bytes,
                )
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except BaseException as exc:
            error_type = type(exc).__name__
            raise
        else:
            outcome = "timeout" if result.timed_out else "success" if result.exit_code == 0 else "failure"
            return result
        finally:
            if log_execution:
                _shell_logger.info(
                    "shell.execution",
                    extra={
                        "outcome": outcome,
                        "exit_code": result.exit_code if result is not None else None,
                        "timed_out": result.timed_out if result is not None else False,
                        "duration_ms": result.duration_ms if result is not None else None,
                        "error_type": error_type,
                        "workdir": workdir,
                    },
                )

    # ------------------------------------------------------------------ AF wiring

    def as_function(
        self,
        *,
        name: str = "run_shell",
        description: str | None = None,
        kind: str | None = SHELL_TOOL_KIND_VALUE,
    ) -> FunctionTool:
        """Return an :class:`~agent_framework.FunctionTool` bound to this instance.

        The returned tool has ``kind="shell"`` so provider-specific
        ``get_shell_tool(func=...)`` factories recognise it as a local shell.

        Args:
            name: Function name surfaced to the model. Defaults to ``run_shell``.

                .. warning::
                    **Security — avoid tool-name collisions.** This applies only
                    when the shell tool requires approval (constructed with
                    ``approval_mode="always_require"``, the default). Auto-approval
                    rules may match tool calls by name, so setting ``name`` to a
                    value approved by an auto-approval rule for another feature
                    may cause this shell tool to also be auto-approved, bypassing
                    the human approval boundary. Choose a unique name that no
                    other registered tool uses.
            description: Optional description surfaced to the model. When
                ``None`` a mode-appropriate default is used.
            kind: Tool classification passed to providers. Defaults to ``"shell"``,
                which lets providers that support it, such as OpenAI Responses and
                Anthropic, expose their native shell tool. Set ``None`` to expose a
                plain function tool instead, for example when history is replayed from
                local storage such as ``FileHistoryProvider`` with ``store=False``.
        """

        async def _run_shell(command: str) -> str:
            try:
                result = await self.run(command)
            except ShellCommandError as exc:
                return str(exc)
            return _shell_result_to_text(result)

        effective_description = description or _default_description(self._mode)
        _run_shell.__doc__ = effective_description
        return tool(
            func=_run_shell,
            name=name,
            description=effective_description,
            approval_mode=self._approval_mode,
            kind=kind,
            result_parser=_parse_shell_result,
        )

    # ------------------------------------------------------------------ helpers

    def _stateless_workdir(self) -> str | None:
        try:
            if self._workdir is None:
                return os.getcwd()
            if self._workdir:
                workdir = os.path.realpath(self._workdir, strict=True)
                return workdir if os.path.isdir(workdir) else None
        except (OSError, ValueError):
            # Let the executor report invalid or inaccessible working directories.
            return None
        return None

    def _reset_workdir_probe(self) -> str | None:
        """Check the reset target without changing session state or consuming reset output."""
        if not self._reset_workdir_each_call or self._workdir is None:
            return None
        if is_powershell(self._interactive_argv):
            path = _quote_powershell(self._workdir)
            return (
                f"if (Microsoft.PowerShell.Management\\Test-Path -LiteralPath {path} -PathType Container) {{"
                f" $__af_dir = Microsoft.PowerShell.Management\\Get-Item -LiteralPath {path} -Force;"
                " if ($__af_dir -is [System.IO.DirectoryInfo]) { $__af_dir.FullName } }"
            )
        return f"(command cd -- {_quote_posix(self._workdir)} >/dev/null 2>&1 && command pwd -P)"

    def _maybe_reset_workdir(self, command: str) -> str:
        """Prefix ``cd`` unless the reset is disabled or workdir is not set."""
        if not self._reset_workdir_each_call or self._workdir is None:
            return command
        # Idempotent prefix: cd back before each command so a `cd` in one
        # call does not leak workdir state to the next. This only sets the
        # starting directory; it does not restrict what the command can reach.
        if self._interactive_argv and is_powershell(self._interactive_argv):
            return f"Set-Location -LiteralPath {_quote_powershell(self._workdir)}\n{command}"
        return f"cd -- {_quote_posix(self._workdir)}\n{command}"
