# Copyright (c) Microsoft. All rights reserved.

"""Stateless shell executor.

Each call to :func:`run_stateless` spawns a fresh subprocess, captures
stdout/stderr concurrently, enforces a timeout by killing the whole process
tree, and truncates oversized output. Matches the behaviour of AutoGen's
``LocalCommandLineCodeExecutor`` and OpenAI Agents SDK's ``local_shell``
protocol.
"""

from __future__ import annotations

import asyncio
import subprocess  # ruff:ignore[suspicious-subprocess-import]  # nosec B404 - executing user shell commands is the whole point
import sys
import time
from collections.abc import Mapping, Sequence

from ._capture import _ProcessOutput  # pyright: ignore[reportPrivateUsage] - shared shell capture
from ._killtree import kill_process_tree
from ._resolve import is_powershell
from ._truncate import _validate_output_limit  # pyright: ignore[reportPrivateUsage] - shared limit validation
from ._types import ShellResult

_POWERSHELL_EXIT_CODE_TRAILER = """if ($?) {
    exit 0
} else {
    # PowerShell -Command maps most non-zero native process codes to 1. Use
    # Use $LASTEXITCODE only for a direct final pipeline. A chain's final
    # syntactic pipeline might have been short-circuited.
    $__af_statements = $MyInvocation.MyCommand.ScriptBlock.Ast.EndBlock.Statements
    $__af_last_statement = $__af_statements[$__af_statements.Count - 2]
    if ($__af_last_statement -is [System.Management.Automation.Language.PipelineAst]) {
        # A failed redirection or argument evaluation can leave a prior
        # process's status in $LASTEXITCODE. Capture errors before lookup.
        $__af_last_error = $Error[0]
        $__af_invocation = $__af_last_error.InvocationInfo
        $__af_extent = $__af_last_statement.Extent
        if (
            $null -ne $__af_invocation -and
            $__af_invocation.ScriptLineNumber -ge $__af_extent.StartLineNumber -and
            $__af_invocation.ScriptLineNumber -le $__af_extent.EndLineNumber -and
            ($__af_invocation.ScriptLineNumber -gt $__af_extent.StartLineNumber -or
                $__af_invocation.OffsetInLine -ge $__af_extent.StartColumnNumber) -and
            ($__af_invocation.ScriptLineNumber -lt $__af_extent.EndLineNumber -or
                $__af_invocation.OffsetInLine -lt $__af_extent.EndColumnNumber) -and
            $__af_last_error.FullyQualifiedErrorId -notin @(
                'NativeCommandError', 'NativeCommandErrorMessage', 'ProgramExitedWithNonZeroCode'
            )
        ) {
            exit 1
        }
        $__af_last_command = $__af_last_statement.PipelineElements[-1]
        if ($__af_last_command -is [System.Management.Automation.Language.CommandAst]) {
            $__af_last_command_name = $__af_last_command.GetCommandName()
            if ($null -eq $__af_last_command_name -and $__af_last_command.CommandElements.Count -gt 0) {
                $__af_first_element = $__af_last_command.CommandElements[0]
                if ($__af_first_element -is [System.Management.Automation.Language.VariableExpressionAst]) {
                    $__af_path = $__af_first_element.VariablePath
                    if ($__af_path.DriveName -eq 'env') {
                        $__af_name = [Environment]::GetEnvironmentVariable(
                            $__af_path.UserPath.Substring($__af_path.DriveName.Length + 1)
                        )
                    } elseif ($__af_path.IsVariable) {
                        $__af_name = $ExecutionContext.SessionState.PSVariable.GetValue($__af_path.UserPath)
                    } else {
                        $__af_name = $null
                    }
                    if ($__af_name -is [string]) {
                        $__af_last_command_name = $__af_name
                    }
                } elseif (
                    $__af_first_element -is [System.Management.Automation.Language.ExpandableStringExpressionAst] -and
                    $__af_first_element.Extent.Text -match '^"[^"`]*"$'
                ) {
                    # Substitute simple string variables at their AST offsets,
                    # without evaluating subexpressions or expanding values again.
                    $__af_text = $__af_first_element.Extent.Text
                    for ($__af_i = $__af_first_element.NestedExpressions.Count - 1; $__af_i -ge 0; $__af_i--) {
                        $__af_expression = $__af_first_element.NestedExpressions[$__af_i]
                        if ($__af_expression -isnot [System.Management.Automation.Language.VariableExpressionAst]) {
                            $__af_text = $null
                            break
                        }
                        $__af_path = $__af_expression.VariablePath
                        if ($__af_path.DriveName -eq 'env') {
                            $__af_value = [Environment]::GetEnvironmentVariable(
                                $__af_path.UserPath.Substring($__af_path.DriveName.Length + 1)
                            )
                        } elseif ($__af_path.IsVariable) {
                            $__af_value = $ExecutionContext.SessionState.PSVariable.GetValue($__af_path.UserPath)
                        } else {
                            $__af_text = $null
                            break
                        }
                        if ($__af_value -isnot [string]) {
                            $__af_text = $null
                            break
                        }
                        $__af_start = $__af_expression.Extent.StartOffset - $__af_first_element.Extent.StartOffset
                        $__af_length = $__af_expression.Extent.Text.Length
                        $__af_text = $__af_text.Remove($__af_start, $__af_length).Insert($__af_start, $__af_value)
                    }
                    if ($null -ne $__af_text) {
                        $__af_last_command_name = $__af_text.Substring(1, $__af_text.Length - 2)
                    }
                } elseif ($__af_first_element -is [System.Management.Automation.Language.StringConstantExpressionAst]) {
                    $__af_last_command_name = $__af_first_element.Value
                }
            }
            if ($__af_last_command_name -is [string] -and $__af_last_command_name) {
                $__af_command = Get-Command -Name $__af_last_command_name -ErrorAction SilentlyContinue
                if ($__af_command -is [System.Management.Automation.AliasInfo]) {
                    $__af_command = $__af_command.ResolvedCommand
                }
                if ($__af_command -is [System.Management.Automation.ApplicationInfo]) {
                    if ($LASTEXITCODE -is [int] -and $LASTEXITCODE -ne 0) {
                        exit $LASTEXITCODE
                    }
                }
            }
        }
    }
    exit 1
}
"""


def _popen_kwargs_for_group() -> dict[str, object]:
    """Platform-specific process-group isolation so we can kill children too."""
    if sys.platform == "win32":
        # CREATE_NEW_PROCESS_GROUP lets CTRL_BREAK_EVENT hit the whole group.
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


async def run_stateless(
    argv: Sequence[str],
    command: str,
    *,
    workdir: str | None,
    env: Mapping[str, str] | None,
    timeout: float | None,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
) -> ShellResult:
    """Execute ``command`` via ``argv`` + ``-c``/``-Command`` + command.

    Args:
        argv: Base shell invocation (from :func:`resolve_shell` with
            ``interactive=False``).
        command: User command string.
        workdir: Working directory, or ``None`` to inherit.
        env: Environment variables, or ``None`` to inherit the current
            process environment.
        timeout: Seconds before the process tree is killed; ``None`` disables.
        max_stdout_bytes: Positive retained byte allowance for normal output.
        max_stderr_bytes: Positive retained byte allowance for error output.
    """
    _validate_output_limit(max_stdout_bytes, name="max_stdout_bytes")
    _validate_output_limit(max_stderr_bytes, name="max_stderr_bytes")
    # For PowerShell we prepend a UTF-8 encoding preamble so powershell.exe
    # on Windows (cp1252 by default) doesn't mojibake non-ASCII output.
    if is_powershell(argv):
        command = (
            "$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            + command
            + "\n"
            + _POWERSHELL_EXIT_CODE_TRAILER
        )
    full_argv = [*argv, command]
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *full_argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=workdir,
        env=dict(env) if env is not None else None,
        **_popen_kwargs_for_group(),  # type: ignore[arg-type]
    )

    timed_out = False
    output = _ProcessOutput(proc, max_stdout_bytes=max_stdout_bytes, max_stderr_bytes=max_stderr_bytes)
    try:
        try:
            await output.wait(timeout)
        except TimeoutError:
            timed_out = True
            await kill_process_tree(proc)
            await output.finish()
        except BaseException:
            await kill_process_tree(proc)
            raise
    finally:
        await output.close()

    duration_ms = int((time.monotonic() - started) * 1000)
    stdout_str, stdout_truncated = output.stdout.format()
    stderr_str, stderr_truncated = output.stderr.format()

    return ShellResult(
        stdout=stdout_str,
        stderr=stderr_str,
        exit_code=proc.returncode if proc.returncode is not None else -1,
        duration_ms=duration_ms,
        truncated=stdout_truncated or stderr_truncated,
        timed_out=timed_out,
    )
