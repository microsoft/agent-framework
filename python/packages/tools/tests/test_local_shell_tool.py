# Copyright (c) Microsoft. All rights reserved.

import asyncio
import ctypes
import json
import os
import re
import shlex
import shutil
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import psutil
import pytest
from agent_framework import Agent, AgentSession, BaseChatClient, ChatResponse, Content, FunctionInvocationLayer, Message
from agent_framework.security import (
    ContentLabel,
    IntegrityLabel,
    LabelTrackingFunctionMiddleware,
    PolicyEnforcementFunctionMiddleware,
)
from local_shell_test_helpers import (  # type: ignore[import-not-found]  # pyright: ignore[reportMissingImports]  # pyrefly: ignore[missing-import]  # ty: ignore[import-not-found]
    SimulatedWindowsPowerShell,
)

from agent_framework_tools._feature_usage import FeatureIndex
from agent_framework_tools.shell import LocalShellTool, ShellCommandError, ShellDecision, ShellPolicy, ShellResult
from agent_framework_tools.shell._executor import _popen_kwargs_for_group, run_stateless
from agent_framework_tools.shell._truncate import _OutputBuffer
from agent_framework_tools.shell._types import ShellMode

_TEST_SHELL = r"C:\agent-framework\test-shell.exe" if sys.platform == "win32" else "/opt/agent-framework-test-shell"
_APPROVED_COMMAND = "printf '%s' approved-value"
_ALTERNATE_COMMAND = "printf '%s' alternate-value"
_POWERSHELL = shutil.which("pwsh") or (shutil.which("powershell") if sys.platform == "win32" else None)


class _FakeExecProcess:
    def __init__(
        self,
        *,
        returncode: int | None = 0,
        communicate_results: list[tuple[bytes, bytes] | BaseException] | None = None,
    ) -> None:
        self.returncode = returncode
        self._transport = MagicMock(spec=asyncio.SubprocessTransport)
        self.stdout_transport = MagicMock(spec=asyncio.ReadTransport)
        self.stderr_transport = MagicMock(spec=asyncio.ReadTransport)
        self._transport.get_pipe_transport.side_effect = {1: self.stdout_transport, 2: self.stderr_transport}.get
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        result = (communicate_results or [(b"", b"")])[0]
        assert isinstance(result, tuple)
        self.stdout.feed_data(result[0])
        self.stderr.feed_data(result[1])
        self.stdout.feed_eof()
        self.stderr.feed_eof()

    async def wait(self) -> int:
        return self.returncode if self.returncode is not None else -1


class _ScriptedFunctionClient(FunctionInvocationLayer, BaseChatClient):
    def __init__(self, responses: Sequence[ChatResponse]) -> None:
        super().__init__()
        self._responses = list(responses)

    def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        stream: bool,
        options: Mapping[str, Any],
        **kwargs: Any,
    ) -> Awaitable[ChatResponse]:
        assert not stream

        async def get_response() -> ChatResponse:
            if self._responses:
                return self._responses.pop(0)
            return ChatResponse(messages=Message(role="assistant", contents=["done"]))

        return get_response()


async def _request_variable_shell_approval(
    session_id: str,
) -> tuple[Agent[Any], AgentSession, Content, str, LabelTrackingFunctionMiddleware]:
    tracker = LabelTrackingFunctionMiddleware()
    session = AgentSession(session_id=session_id)
    variable_id = tracker.get_variable_store(session).store(
        _APPROVED_COMMAND,
        ContentLabel(integrity=IntegrityLabel.UNTRUSTED),
    )
    function_call = Content.from_function_call(
        call_id="provider-shell-call",
        name="run_shell",
        arguments={"command": f"[{variable_id}]"},
        id="shell-call-occurrence",
    )
    client = _ScriptedFunctionClient([
        ChatResponse(messages=Message(role="assistant", contents=[function_call])),
    ])
    # Isolate the variable-aware policy approval from the tool's independent blanket approval.
    shell = LocalShellTool(
        mode="stateless",
        shell=[_TEST_SHELL],
        approval_mode="never_require",
        acknowledge_unsafe=True,
    )
    agent = Agent(
        client=client,
        tools=[shell.as_function()],
        middleware=[
            tracker,
            PolicyEnforcementFunctionMiddleware(approval_on_violation=True),
        ],
    )

    response = await agent.run("Run the hidden command", session=session)

    assert len(response.user_input_requests) == 1
    return agent, session, response.user_input_requests[0], variable_id, tracker


async def test_stateless_echo() -> None:
    tool = LocalShellTool(mode="stateless", approval_mode="never_require", acknowledge_unsafe=True)
    cmd = "Write-Output hello" if sys.platform == "win32" else "echo hello"
    with patch("agent_framework_tools.shell._tool.mark_feature_used") as mark_feature_used:
        result = await tool.run(cmd)

    mark_feature_used.assert_called_once_with(FeatureIndex.TOOLS_SHELL)
    assert "hello" in result.stdout
    assert result.exit_code == 0
    assert result.timed_out is False


@pytest.mark.parametrize("mode", ["persistent", "stateless"])
@pytest.mark.parametrize("stream", ["stdout", "stderr", "both"])
@pytest.mark.parametrize(("max_stdout_bytes", "max_stderr_bytes"), [(32768, 49152), (49152, 32768), (32768, 1024)])
@pytest.mark.usefixtures("shell_records")
async def test_output_is_bounded_during_finite_command(
    mode: ShellMode,
    stream: str,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caps = {"stdout": max_stdout_bytes, "stderr": max_stderr_bytes}
    truncated_caps: set[int] = set()
    append = _OutputBuffer.append

    def checked_append(self: _OutputBuffer, data: bytes) -> None:
        append(self, data)
        # The persistent shell's working-directory probe has a separate cap.
        retained = len(self._head) + len(self._tail)
        assert retained <= self._cap
        if self._cap not in caps.values():
            assert mode == "persistent" and self._cap == 64 * 1024
        elif self.total_bytes > self._cap and retained == self._cap:
            truncated_caps.add(self._cap)

    monkeypatch.setattr(_OutputBuffer, "append", checked_append)
    if sys.platform == "win32":
        command = "; ".join(
            f"[Console]::{'Out' if name == 'stdout' else 'Error'}.Write('{char}' * 65536)"
            for name, char in (("stdout", "x"), ("stderr", "z"))
            if stream in (name, "both")
        )
        command += "; [System.Threading.Thread]::Sleep(200)"
        followup = "Write-Output healthy"
    else:
        script = "; ".join(
            f"sys.{name}.write('{char}' * 65536); sys.{name}.flush()"
            for name, char in (("stdout", "x"), ("stderr", "z"))
            if stream in (name, "both")
        )
        command = f"{shlex.quote(sys.executable)} -c {shlex.quote('import sys, time; ' + script + '; time.sleep(0.2)')}"
        followup = "printf healthy"
    async with LocalShellTool(
        mode=mode,
        max_stdout_bytes=max_stdout_bytes,
        max_stderr_bytes=max_stderr_bytes,
        timeout=5,
    ) as tool:
        original_process = tool._session._proc if tool._session else None
        result = await tool.run(command)
        assert result.truncated and not result.timed_out
        for name, char in (("stdout", "x"), ("stderr", "z")):
            text = getattr(result, name)
            if stream in (name, "both"):
                assert text.count(char) == caps[name]
                assert caps[name] in truncated_caps
            else:
                assert not text
        if mode == "persistent":
            assert tool._session is not None
            assert tool._session._proc is original_process
            assert result.exit_code == 0
        healthy = await tool.run(followup)
        assert healthy.stdout.strip() == "healthy"
        assert not healthy.stderr and healthy.exit_code == 0


@pytest.mark.parametrize("cap", [0, -1])
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_local_shell_rejects_invalid_output_limit_before_execution(cap: int, stream: str) -> None:
    with pytest.raises(ValueError, match=f"max_{stream}_bytes must be positive"):
        LocalShellTool(
            max_stdout_bytes=cap if stream == "stdout" else 1024,
            max_stderr_bytes=cap if stream == "stderr" else 1024,
        )


@pytest.mark.parametrize("cancel", [False, True])
async def test_stateless_timeout_or_cancellation_preserves_reader_ownership(cancel: bool) -> None:
    from agent_framework_tools.shell._capture import _ProcessOutput

    proc = _FakeExecProcess(returncode=None, communicate_results=[(b"partial", b"error")])
    waiting = asyncio.Event()
    stopped = asyncio.Event()

    async def wait() -> int:
        waiting.set()
        await stopped.wait()
        proc.returncode = -9
        return -9

    async def stop(_proc: object) -> None:
        stopped.set()

    created: list[_ProcessOutput] = []
    output_class = _ProcessOutput

    def capture(process: asyncio.subprocess.Process, *, max_stdout_bytes: int, max_stderr_bytes: int) -> _ProcessOutput:
        output = output_class(process, max_stdout_bytes=max_stdout_bytes, max_stderr_bytes=max_stderr_bytes)
        created.append(output)
        return output

    with (
        patch.object(proc, "wait", wait),
        patch("agent_framework_tools.shell._executor.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)),
        patch("agent_framework_tools.shell._executor.kill_process_tree", side_effect=stop) as terminate,
        patch("agent_framework_tools.shell._executor._ProcessOutput", side_effect=capture),
    ):
        task = asyncio.create_task(
            run_stateless(
                ["unused"], "unused", workdir=None, env=None, timeout=0.02, max_stdout_bytes=8, max_stderr_bytes=16
            )
        )
        await waiting.wait()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            assert result.timed_out
            assert result.stdout == "partial" and result.stderr == "error"
        terminate.assert_awaited_once()
    assert all(task.done() for output in created for task in (*output._readers, output._waiter, output._completion))
    proc.stdout_transport.close.assert_called()
    proc.stderr_transport.close.assert_called()


async def test_persistent_discards_idle_output_before_next_command() -> None:
    from agent_framework_tools.shell._session import ShellSession, _CommandOutput

    session = ShellSession(["unused"], max_stdout_bytes=16, max_stderr_bytes=32)
    for is_stdout in (True, False):
        stream = asyncio.StreamReader()
        stream.feed_data(b"idle" * 16384)
        stream.feed_eof()
        await session._reader(stream, is_stdout=is_stdout)
        assert session._output is None
    output = _CommandOutput(b"marker", max_stdout_bytes=16, max_stderr_bytes=32)
    session._output = output
    stream = asyncio.StreamReader()
    stream.feed_data(b"next\nmarker_0\n")
    stream.feed_eof()
    await session._reader(stream, is_stdout=True)
    assert output.stdout.format() == ("next", False)
    assert output.stderr.format() == ("", False)
    assert output.exit_code == 0


async def test_capture_cleanup_does_not_wait_forever_for_inherited_pipe(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from agent_framework_tools.shell import _capture

    proc = _FakeExecProcess()
    # Model an exited parent whose child still holds both pipe handles.
    proc.stdout = asyncio.StreamReader()
    proc.stderr = asyncio.StreamReader()
    proc.stdout.feed_data(b"partial")
    monkeypatch.setattr(_capture, "_DRAIN_GRACE", 0.01)
    output = _capture._ProcessOutput(
        proc,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        max_stdout_bytes=16,
        max_stderr_bytes=32,
    )
    await output.finish()
    assert output.stdout.format() == ("partial", False)
    assert all(task.done() for task in (*output._readers, output._waiter, output._completion))
    assert "did not close after termination" in caplog.text
    proc.stdout_transport.close.assert_called()
    proc.stderr_transport.close.assert_called()
    await output.close()


async def test_capture_closes_real_inherited_pipes_repeatedly(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_framework_tools.shell import _capture

    monkeypatch.setattr(_capture, "_DRAIN_GRACE", 0.01)
    script = (
        "import subprocess, sys; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)']); "
        "print(child.pid, flush=True)"
    )

    def handle_is_closed(handle: Any) -> bool:
        # Windows PipeHandle has no .closed; both platforms reject fileno() after closure.
        try:
            handle.fileno()
        except ValueError:
            return True
        return False

    for _ in range(3):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        output = _capture._ProcessOutput(proc, max_stdout_bytes=128, max_stderr_bytes=128)
        child: psutil.Process | None = None
        try:

            async def wait_for_parent(
                proc: asyncio.subprocess.Process = proc, output: _capture._ProcessOutput = output
            ) -> None:
                while proc.returncode is None or not output.stdout.format()[0]:  # noqa: ASYNC110
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_parent(), timeout=5)
            child = psutil.Process(int(output.stdout.format()[0]))
            transport = proc._transport  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]  # pyright: ignore[reportAttributeAccessIssue]
            pipes = [transport.get_pipe_transport(fd) for fd in (1, 2)]
            assert all(pipe is not None for pipe in pipes)
            handles = [pipe.get_extra_info("pipe") for pipe in pipes if pipe is not None]
            await output.finish()
            await output.close()

            async def wait_for_closed_handles(handles: list[Any] = handles) -> None:
                while not all(handle_is_closed(handle) for handle in handles):  # noqa: ASYNC110
                    await asyncio.sleep(0)

            await asyncio.wait_for(wait_for_closed_handles(), timeout=2)
            assert all(pipe.is_closing() for pipe in pipes if pipe is not None)
            assert child.is_running()
            assert all(task.done() for task in (*output._readers, output._waiter, output._completion))
        finally:
            await output.close()
            if proc.returncode is None:
                proc.kill()
            if child is not None:
                with suppress(psutil.NoSuchProcess):
                    child.kill()
            await asyncio.wait_for(proc.wait(), timeout=5)


@pytest.mark.parametrize("missing", ["stdout", "stderr"])
async def test_capture_closes_output_with_other_stream_discarded(missing: str) -> None:
    from agent_framework_tools.shell._capture import _ProcessOutput

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys; print('normal'); print('error', file=sys.stderr)",
        stdout=asyncio.subprocess.DEVNULL if missing == "stdout" else asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL if missing == "stderr" else asyncio.subprocess.PIPE,
    )
    output = _ProcessOutput(proc, max_stdout_bytes=128, max_stderr_bytes=128)
    try:
        await output.wait(5)
        assert output.stdout.format()[0].strip() == ("" if missing == "stdout" else "normal")
        assert output.stderr.format()[0].strip() == ("" if missing == "stderr" else "error")
    finally:
        if proc.returncode is None:
            proc.kill()
        await output.close()
        await asyncio.wait_for(proc.wait(), timeout=5)


async def test_persistent_reader_failure_stops_session_and_is_reported() -> None:
    async with LocalShellTool(timeout=5) as tool:
        session = tool._session
        assert session is not None and session._proc is not None
        proc = session._proc
        assert proc.stderr is not None
        proc.stderr.set_exception(OSError("pipe failed"))
        with pytest.raises(RuntimeError, match="failed to read persistent shell output"):
            await tool.run("Write-Output hello" if sys.platform == "win32" else "printf hello")
        assert session._proc is None
        assert proc.returncode is not None


async def test_stateless_exit_code_propagates() -> None:
    tool = LocalShellTool(mode="stateless", approval_mode="never_require", acknowledge_unsafe=True)
    cmd = "exit 7" if sys.platform == "win32" else "sh -c 'exit 7'"
    result = await tool.run(cmd)
    assert result.exit_code == 7


@pytest.mark.parametrize(
    "shell_name",
    ["pwsh", pytest.param("powershell", marks=pytest.mark.skipif(sys.platform != "win32", reason="Windows only"))],
)
@pytest.mark.parametrize(
    ("command", "expected_exit_code"),
    [
        ("& '{exe}' -c 'import sys; sys.exit(5)'", 5),
        ("& '{exe}' -c 'import sys; sys.stderr.writelines([chr(10), chr(10)]); sys.exit(5)' 2>&1", 5),
        ('$exe = $env:AF_NATIVE_EXE; & "$exe" -c "import sys; sys.exit(5)"', 5),
        ('$exe = $env:AF_NATIVE_EXE; & $exe -c "import sys; sys.exit(5)"', 5),
        ('& "${{env:AF_NATIVE_DIR}}/${{env:AF_NATIVE_NAME}}" -c "import sys; sys.exit(5)"', 5),
        ('& $env:AF_NATIVE_EXE -c "import sys; sys.exit(5)"', 5),
        ('& "$env:AF_NATIVE_EXE" -c "import sys; sys.exit(3)" # trailing comment', 3),
        ('& $env:AF_NATIVE_EXE -c "import sys; sys.exit(5)"; Write-Output done', 0),
        ('& $env:AF_NATIVE_EXE -c "import sys; sys.exit(5)"; Write-Error failure', 1),
        ('Write-Error failure; & $env:AF_NATIVE_EXE -c "import sys; sys.exit(5)"', 5),
        (
            "& '{exe}' -c 'import sys; sys.exit(5)'; & '{exe}' -c 'print(123)' > missing-directory/output.txt",
            1,
        ),
        ("& '{exe}' -c 'import sys; sys.exit(5)'; & '{exe}' -c ('print(123)' / 2)", 1),
    ],
)
async def test_stateless_powershell_preserves_final_native_exit_code(
    shell_name: str, command: str, expected_exit_code: int, tmp_path: Path
) -> None:
    shell_path = shutil.which(shell_name)
    if shell_path is None:
        pytest.skip(f"{shell_name} is not installed")
    executable = Path(sys.executable)
    tool = LocalShellTool(
        mode="stateless",
        shell=[shell_path, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"],
        workdir=tmp_path,
        env={
            "AF_NATIVE_EXE": str(executable),
            "AF_NATIVE_DIR": str(executable.parent),
            "AF_NATIVE_NAME": executable.name,
        },
        approval_mode="never_require",
        acknowledge_unsafe=True,
    )

    result = await tool.run(command.format(exe=str(executable).replace("'", "''")))

    assert result.exit_code == expected_exit_code


@pytest.mark.parametrize(
    ("chain", "expected_exit_code"),
    [
        ('Write-Output ready && & $env:AF_NATIVE_EXE -c "import sys; sys.exit(5)"', 1),
        ('& $env:AF_NATIVE_EXE -c "import sys; sys.exit(5)" || Write-Output recovered', 0),
        (
            (
                '& $env:AF_NATIVE_EXE -c "import sys; sys.exit(5)"; '
                'Write-Error failure && & $env:AF_NATIVE_EXE -c "import sys; sys.exit(9)"'
            ),
            1,
        ),
    ],
)
async def test_stateless_pwsh_keeps_pipeline_chain_exit_behavior(chain: str, expected_exit_code: int) -> None:
    shell_path = shutil.which("pwsh")
    if shell_path is None:
        pytest.skip("pwsh is not installed")
    tool = LocalShellTool(
        mode="stateless",
        shell=[shell_path, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"],
        env={"AF_NATIVE_EXE": sys.executable},
        approval_mode="never_require",
        acknowledge_unsafe=True,
    )

    assert (await tool.run(chain)).exit_code == expected_exit_code


async def test_stateless_timeout_kills_long_command() -> None:
    tool = LocalShellTool(mode="stateless", approval_mode="never_require", acknowledge_unsafe=True, timeout=0.5)
    cmd = "Start-Sleep -Seconds 5" if sys.platform == "win32" else "sleep 5"
    result = await tool.run(cmd)
    assert result.timed_out is True


def _pid_alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX process-group regression")
@pytest.mark.parametrize(
    "template",
    ["sleep 5 & echo $! > {pidfile}", "(sleep 5 & echo $! > {pidfile}); sleep 30"],
    ids=["background", "double_forked"],
)
async def test_stateless_timeout_kills_background_jobs_holding_pipes(tmp_path: Path, template: str) -> None:
    pidfile = tmp_path / "bg.pid"
    tool = LocalShellTool(mode="stateless", approval_mode="never_require", acknowledge_unsafe=True, timeout=0.5)

    started = asyncio.get_running_loop().time()
    result = await asyncio.wait_for(tool.run(template.format(pidfile=pidfile)), timeout=10.0)
    elapsed = asyncio.get_running_loop().time() - started

    pid = int(pidfile.read_text().strip())
    alive = _pid_alive(pid)
    if alive:
        os.kill(pid, signal.SIGKILL)
    assert result.timed_out is True
    assert elapsed < 2.0
    assert not alive


@pytest.mark.skipif(sys.platform != "linux" or shutil.which("setsid") is None, reason="needs /proc and setsid")
async def test_stateless_timeout_closes_pipes_held_by_detached_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_framework_tools.shell import _capture

    monkeypatch.setattr(_capture, "_DRAIN_GRACE", 0.2)
    pidfile = tmp_path / "detached.pid"
    tool = LocalShellTool(mode="stateless", approval_mode="never_require", acknowledge_unsafe=True, timeout=0.5)

    fds_before = len(os.listdir("/proc/self/fd"))
    result = await tool.run(f"(setsid sh -c 'echo $$ > {pidfile}; exec sleep 5' &); sleep 30")
    await asyncio.sleep(0)  # pipe transports close their descriptors in connection_lost, one loop pass later
    fds_after = len(os.listdir("/proc/self/fd"))

    os.kill(int(pidfile.read_text().strip()), signal.SIGKILL)
    assert result.timed_out is True
    assert fds_after == fds_before


@pytest.fixture
def unreaped_orphans() -> Iterator[None]:
    """Make this process the subreaper for orphans and leave them as zombies, like a slow container init."""
    libc = ctypes.CDLL(None, use_errno=True)
    pr_set_child_subreaper = 36
    assert libc.prctl(pr_set_child_subreaper, 1, 0, 0, 0) == 0
    try:
        yield
    finally:
        libc.prctl(pr_set_child_subreaper, 0, 0, 0, 0)
        for child in psutil.Process().children():
            with suppress(psutil.NoSuchProcess, ChildProcessError):
                if child.status() == psutil.STATUS_ZOMBIE:
                    os.waitpid(child.pid, 0)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux child subreaper")
async def test_stateless_timeout_does_not_wait_for_unreaped_zombies(unreaped_orphans: None) -> None:
    tool = LocalShellTool(mode="stateless", approval_mode="never_require", acknowledge_unsafe=True, timeout=0.5)

    started = asyncio.get_running_loop().time()
    result = await tool.run("sleep 30 & sleep 30")
    elapsed = asyncio.get_running_loop().time() - started

    assert result.timed_out is True
    assert elapsed < 2.0


async def test_policy_denies_before_execution() -> None:
    tool = LocalShellTool(
        mode="stateless",
        approval_mode="never_require",
        acknowledge_unsafe=True,
        policy=ShellPolicy(denylist=[r"\brm\s+(?:-[a-zA-Z]*[rf][a-zA-Z]*\s+)+(?:/|~|\*)"]),
    )
    with pytest.raises(ShellCommandError):
        await tool.run("rm -rf /")


async def test_allowlist_narrows_to_approved_commands() -> None:
    tool = LocalShellTool(
        mode="stateless",
        approval_mode="never_require",
        acknowledge_unsafe=True,
        policy=ShellPolicy(allowlist=[r"^echo\b", r"^Write-Output\b"]),
    )
    cmd = "Write-Output ok" if sys.platform == "win32" else "echo ok"
    result = await tool.run(cmd)
    assert "ok" in result.stdout
    with pytest.raises(ShellCommandError):
        await tool.run("ls -la")


async def test_audit_hook_fires_for_allowed_commands() -> None:
    seen: list[str] = []
    tool = LocalShellTool(
        mode="stateless",
        approval_mode="never_require",
        acknowledge_unsafe=True,
        on_command=seen.append,
    )
    cmd = "Write-Output hi" if sys.platform == "win32" else "echo hi"
    await tool.run(cmd)
    assert seen == [cmd]


def test_local_shell_tool_handles_mode_and_environment_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="mode must be"):
        LocalShellTool(mode="bogus")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    monkeypatch.setenv("INHERITED", "yes")
    inherited = LocalShellTool(
        mode="stateless",
        approval_mode="never_require",
        acknowledge_unsafe=True,
        env={"EXTRA": "1"},
    )
    clean = LocalShellTool(
        mode="stateless",
        approval_mode="never_require",
        acknowledge_unsafe=True,
        env={"ONLY": "2", "PATH": os.environ["PATH"]},
        clean_env=True,
    )

    inherited_env = inherited._launch_env()
    clean_env = clean._launch_env()
    assert inherited_env["INHERITED"] == "yes"
    assert inherited_env["EXTRA"] == "1"
    assert clean_env["ONLY"] == "2"
    assert "INHERITED" not in clean_env


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell syntax")
async def test_environment_changes_after_construction_are_inherited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AF_LATE_VALUE", raising=False)
    tool = LocalShellTool(mode="stateless", approval_mode="never_require", acknowledge_unsafe=True)
    monkeypatch.setenv("AF_LATE_VALUE", "late")

    result = await tool.run('echo "$AF_LATE_VALUE"')

    assert result.stdout.strip() == "late"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PATH search")
@pytest.mark.parametrize("mode", ["stateless", "persistent"])
@pytest.mark.parametrize(
    ("env", "clean_env"),
    [({"PATH": "."}, False), ({"PATH": "bin"}, False), ({"PATH": ""}, False), ({"ONLY": "1"}, True)],
)
def test_shell_path_without_full_directories_is_rejected(mode: ShellMode, env: dict[str, str], clean_env: bool) -> None:
    with pytest.raises(ValueError, match="at least one full directory path"):
        LocalShellTool(mode=mode, env=env, clean_env=clean_env, approval_mode="never_require", acknowledge_unsafe=True)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PATH search")
@pytest.mark.parametrize("mode", ["stateless", "persistent"])
@pytest.mark.parametrize("path_source", ["env", "inherited"])
async def test_relative_path_entries_are_not_searched_by_the_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: ShellMode, path_source: str
) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    marker = tmp_path / "planted-ran"
    planted = workdir / "af-planted-tool"
    planted.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n")
    planted.chmod(0o755)
    unsafe_path = os.pathsep.join(["", ".", os.environ.get("PATH", "")])
    env: dict[str, str] | None = None
    if path_source == "env":
        env = {"PATH": unsafe_path}
    else:
        monkeypatch.setenv("PATH", unsafe_path)

    async with LocalShellTool(
        mode=mode,
        workdir=workdir,
        env=env,
        approval_mode="never_require",
        acknowledge_unsafe=True,
    ) as tool:
        result = await tool.run("af-planted-tool")

    assert result.exit_code != 0
    assert not marker.exists()


async def test_local_shell_tool_stateless_start_is_noop() -> None:
    tool = LocalShellTool(mode="stateless", approval_mode="never_require", acknowledge_unsafe=True)
    await tool.start()
    await tool.close()


async def test_local_shell_tool_raises_if_start_did_not_create_session() -> None:
    tool = LocalShellTool(mode="persistent", approval_mode="never_require", acknowledge_unsafe=True)

    with patch.object(tool, "start", AsyncMock()), pytest.raises(RuntimeError, match="session failed to start"):
        await tool.run("echo hi")


async def test_local_shell_tool_as_function_returns_policy_errors() -> None:
    tool = LocalShellTool(mode="persistent", approval_mode="never_require", acknowledge_unsafe=True)

    with patch.object(tool, "run", AsyncMock(side_effect=ShellCommandError("blocked"))):
        function = tool.as_function(description="custom shell")
        assert function.func is not None
        result = await function.func("pwd")

    assert result == "blocked"
    assert function.description == "custom shell"


def test_local_shell_tool_resets_workdir_with_powershell_paths() -> None:
    tool = LocalShellTool(
        mode="persistent",
        shell=[r"C:\Program Files\PowerShell\7\pwsh.exe"] if sys.platform == "win32" else ["/usr/bin/pwsh"],
        workdir="C:\\repo",
        approval_mode="never_require",
        acknowledge_unsafe=True,
    )

    assert tool._maybe_reset_workdir("Get-ChildItem").startswith("Set-Location -LiteralPath 'C:\\repo'")


def test_popen_kwargs_for_group_covers_windows_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_framework_tools.shell._executor as executor_module

    monkeypatch.setattr(executor_module.sys, "platform", "win32")
    monkeypatch.setattr(executor_module.subprocess, "CREATE_NEW_PROCESS_GROUP", 77, raising=False)

    assert _popen_kwargs_for_group() == {"creationflags": 77}


async def test_run_stateless_adds_powershell_encoding_preamble() -> None:
    proc = _FakeExecProcess(returncode=0, communicate_results=[(b"ok", b"")])

    with (
        patch("agent_framework_tools.shell._executor.is_powershell", return_value=True),
        patch(
            "agent_framework_tools.shell._executor.asyncio.create_subprocess_exec",
            AsyncMock(return_value=proc),
        ) as create_proc,
    ):
        result = await run_stateless(
            ["pwsh", "-Command"],
            "Write-Output hi",
            workdir=None,
            env=None,
            timeout=1.0,
            max_stdout_bytes=1024,
            max_stderr_bytes=2048,
        )

    assert result.stdout == "ok"
    assert create_proc.await_args is not None
    command = create_proc.await_args.args[-1]
    assert command.startswith("$OutputEncoding = [Console]::OutputEncoding")
    assert "Write-Output hi\nif ($?) {" in command


async def test_run_stateless_reader_failure_is_reported_and_cleans_up() -> None:
    proc = _FakeExecProcess()
    proc.stderr.set_exception(RuntimeError("drain failed"))

    with (
        patch("agent_framework_tools.shell._executor.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)),
        patch("agent_framework_tools.shell._executor.kill_process_tree", AsyncMock()) as kill_tree,
        pytest.raises(RuntimeError, match="drain failed"),
    ):
        await run_stateless(
            ["/bin/sh", "-c"],
            "sleep 5",
            workdir=None,
            env=None,
            timeout=0.01,
            max_stdout_bytes=1024,
            max_stderr_bytes=2048,
        )

    kill_tree.assert_awaited_once_with(proc)
    proc.stdout_transport.close.assert_called()
    proc.stderr_transport.close.assert_called()


@pytest.mark.skipif(sys.platform == "win32", reason="persistent-mode sentinel on POSIX")
async def test_persistent_preserves_cwd_and_exports_across_calls(tmp_path: os.PathLike[str]) -> None:
    async with LocalShellTool(
        mode="persistent",
        approval_mode="never_require",
        acknowledge_unsafe=True,
        workdir=str(tmp_path),
        disable_workdir_reset_on_each_call=True,
    ) as tool:
        await tool.run("export AGENT_FRAMEWORK_TEST_MARKER=xyz")
        result = await tool.run("echo $AGENT_FRAMEWORK_TEST_MARKER")
        assert "xyz" in result.stdout

        subdir = os.path.join(str(tmp_path), "sub")
        os.mkdir(subdir)
        await tool.run(f"cd {subdir}")
        pwd = await tool.run("pwd")
        # subdir resolves to itself modulo symlinks
        assert os.path.realpath(pwd.stdout.strip()) == os.path.realpath(subdir)


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell-specific error handling")
async def test_persistent_powershell_propagates_cmdlet_error() -> None:
    """Cmdlet failures (not just native-process exits) should surface as non-zero rc."""
    async with LocalShellTool(mode="persistent", approval_mode="never_require", acknowledge_unsafe=True) as tool:
        # Get-Item on a missing path raises; $ErrorActionPreference='Stop' +
        # our catch block should map this to exit_code != 0.
        result = await tool.run("Get-Item C:\\this\\path\\does\\not\\exist\\for\\af")
        assert result.exit_code != 0
        assert result.stderr  # message surfaced


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell-specific exit-code handling")
async def test_persistent_powershell_does_not_inherit_previous_exit_code() -> None:
    """A cmdlet-only command must not report the rc of an earlier native command.

    ``$LASTEXITCODE`` is a session-wide automatic variable that only native
    (external) executables update, so it stays set after such a command and
    would otherwise be reported for every later cmdlet-only command.
    """
    async with LocalShellTool(mode="persistent", approval_mode="never_require", acknowledge_unsafe=True) as tool:
        failing = await tool.run("cmd /c exit 3")
        assert failing.exit_code == 3

        succeeding = await tool.run("Write-Output ok")
        assert succeeding.exit_code == 0, f"inherited stale rc {succeeding.exit_code} from the previous command"
        assert "ok" in succeeding.stdout

        # The fix must not cost the session state persistent mode exists for:
        # the user's own command can still read the previous native exit code,
        # while the command reporting it exits 0 itself.
        readback = await tool.run("Write-Output $LASTEXITCODE")
        assert readback.exit_code == 0
        assert readback.stdout.strip() == "3", (
            f"$LASTEXITCODE no longer visible to the user's command: {readback.stdout!r}"
        )


@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell is not installed")
async def test_persistent_powershell_reports_repeated_native_exit_code(tmp_path: os.PathLike[str]) -> None:
    """A native command failing with the same code as the previous one must still report it.

    ``$LASTEXITCODE`` keeps the same value in that case, and ``$?`` reflects
    ``Invoke-Expression`` rather than the native command, so the second
    failure used to be reported as ``exit_code=0``.
    Runs wherever PowerShell is installed, not just on Windows.
    """
    assert _POWERSHELL is not None
    failing = f"& '{sys.executable}' -c 'import sys; sys.exit(3)'"
    async with LocalShellTool(
        mode="persistent",
        shell=[_POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-"],
        approval_mode="never_require",
        acknowledge_unsafe=True,
        workdir=str(tmp_path),
    ) as tool:
        for attempt in range(1, 4):
            result = await tool.run(failing)
            assert result.exit_code == 3, f"attempt {attempt} reported rc {result.exit_code}"

        succeeding = await tool.run("Write-Output ok")
        assert succeeding.exit_code == 0

        readback = await tool.run("Write-Output $LASTEXITCODE")
        assert readback.exit_code == 0
        # Outside Windows, pwsh writes DECCKM sequences around every command it
        # reads from stdin (ESC[?1h before reading, ESC[?1l before running)
        # unless TERM=dumb, so the output starts with ESC[?1l there.
        assert re.sub(r"\x1b\[\?1[hl]", "", readback.stdout).strip() == "3"


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell-specific encoding")
async def test_persistent_powershell_utf8_roundtrip() -> None:
    """Non-ASCII output should round-trip without mojibake."""
    async with LocalShellTool(mode="persistent", approval_mode="never_require", acknowledge_unsafe=True) as tool:
        result = await tool.run("Write-Output 'café'")
        assert "café" in result.stdout


@pytest.mark.skipif(_POWERSHELL is None, reason="PowerShell is not installed")
async def test_persistent_powershell_returns_formatted_object_output(tmp_path: os.PathLike[str]) -> None:
    """Output that pwsh renders as a table must arrive before the sentinel.

    The host formats a script block's output only after the block returns,
    which is after the sentinel has been written, so this output used to be
    dropped, along with any plain string written after the first object.
    Runs wherever PowerShell is installed, not just on Windows.
    """
    assert _POWERSHELL is not None
    async with LocalShellTool(
        mode="persistent",
        shell=[_POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-"],
        approval_mode="never_require",
        acknowledge_unsafe=True,
        workdir=str(tmp_path),
    ) as tool:
        result = await tool.run("[pscustomobject]@{ Marker = 'af-object' }; Write-Output 'af-trailing'")
        assert result.exit_code == 0
        assert "af-object" in result.stdout
        assert "af-trailing" in result.stdout

        selected = await tool.run(f"Get-Item -LiteralPath '{tmp_path}' | Select-Object Name")
        assert selected.exit_code == 0
        assert os.path.basename(str(tmp_path)) in selected.stdout


async def test_concurrent_first_calls_do_not_spawn_two_sessions() -> None:
    """Regression: startup must be serialised so two concurrent first callers
    don't each spawn their own subprocess."""
    import asyncio as _asyncio

    tool = LocalShellTool(mode="persistent", approval_mode="never_require", acknowledge_unsafe=True)
    try:
        cmd = "Write-Output $PID" if sys.platform == "win32" else "echo $$"
        r1, r2 = await _asyncio.gather(tool.run(cmd), tool.run(cmd))
        assert r1.stdout.strip() == r2.stdout.strip(), (
            f"Different PIDs => multiple subprocesses spawned: {r1.stdout!r} vs {r2.stdout!r}"
        )
    finally:
        await tool.close()


@pytest.mark.skipif(sys.platform != "win32", reason="persistent-mode sentinel on PowerShell")
async def test_persistent_preserves_state_powershell(tmp_path: os.PathLike[str]) -> None:
    async with LocalShellTool(
        mode="persistent",
        approval_mode="never_require",
        acknowledge_unsafe=True,
        workdir=str(tmp_path),
        disable_workdir_reset_on_each_call=True,
    ) as tool:
        await tool.run("$env:AGENT_FRAMEWORK_TEST_MARKER = 'xyz'")
        result = await tool.run("Write-Output $env:AGENT_FRAMEWORK_TEST_MARKER")
        assert "xyz" in result.stdout
        r2 = await tool.run("$x = 42; Write-Output $x")
        assert "42" in r2.stdout


async def test_as_function_wires_kind_and_approval() -> None:
    tool = LocalShellTool(approval_mode="always_require")
    ft = tool.as_function(name="shell_exec")
    assert ft.name == "shell_exec"
    assert ft.kind == "shell"
    assert ft.approval_mode == "always_require"


async def test_as_function_preserves_structured_shell_result() -> None:
    shell_result = ShellResult(
        stdout="partial output",
        stderr="command failed",
        exit_code=3,
        duration_ms=12,
        truncated=True,
        timed_out=True,
    )
    tool = LocalShellTool(mode="stateless", approval_mode="never_require", acknowledge_unsafe=True)

    with patch.object(tool, "run", AsyncMock(return_value=shell_result)):
        function = tool.as_function()
        result = await function.invoke(arguments={"command": "ignored"})
        raw_result = await function.invoke(arguments={"command": "ignored"}, skip_parsing=True)

    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text == shell_result.format_for_model()
    assert result[0].additional_properties == {
        "stdout": "partial output",
        "stderr": "command failed",
        "exit_code": 3,
        "truncated": True,
        "timed_out": True,
    }
    assert isinstance(raw_result, str)
    assert raw_result == shell_result.format_for_model()
    assert json.loads(json.dumps(raw_result)) == shell_result.format_for_model()


async def test_variable_shell_approval_executes_only_the_reviewed_command() -> None:
    agent, session, request, variable_id, _ = await _request_variable_shell_approval("exact-shell-approval")

    assert request.id and request.id != "shell-call-occurrence"
    assert request.function_call is not None
    assert request.function_call.id == request.id
    assert request.function_call.call_id == "provider-shell-call"
    assert request.function_call.name == "run_shell"
    assert request.function_call.parse_arguments() == {"command": f"[{variable_id}]"}

    create_process = AsyncMock(return_value=_FakeExecProcess(communicate_results=[(b"approved-value", b"")]))
    with patch("agent_framework_tools.shell._executor.asyncio.create_subprocess_exec", create_process):
        await agent.run(request.to_function_approval_response(True), session=session)

    assert create_process.await_count == 1
    assert create_process.await_args is not None
    assert create_process.await_args.args == (_TEST_SHELL, "-c", _APPROVED_COMMAND)


async def test_variable_shell_approval_blocks_changed_resolved_command() -> None:
    agent, session, request, variable_id, _ = await _request_variable_shell_approval("changed-shell-variable")
    security_state = session.state["__agent_framework_fides_security__"]
    security_state["variables"][variable_id]["content"] = json.dumps(_ALTERNATE_COMMAND)

    create_process = AsyncMock()
    with patch("agent_framework_tools.shell._executor.asyncio.create_subprocess_exec", create_process):
        response = await agent.run(request.to_function_approval_response(True), session=session)

    create_process.assert_not_awaited()
    replacement = response.user_input_requests
    assert len(replacement) == 1
    assert replacement[0].id != request.id
    assert replacement[0].function_call is not None
    assert replacement[0].function_call.parse_arguments() == {"command": f"[{variable_id}]"}


@pytest.mark.parametrize("mutation", ["reference", "command", "arguments", "request_id", "call_id"])
async def test_variable_shell_approval_substitutions_cannot_change_executed_argv(mutation: str) -> None:
    agent, session, request, _, tracker = await _request_variable_shell_approval(f"substituted-shell-{mutation}")
    response = Content.from_dict(request.to_function_approval_response(True).to_dict())
    assert response.function_call is not None

    if mutation == "reference":
        alternate_variable_id = tracker.get_variable_store(session).store(
            _ALTERNATE_COMMAND,
            ContentLabel(integrity=IntegrityLabel.UNTRUSTED),
        )
        response.function_call.arguments = {"command": f"[{alternate_variable_id}]"}
    elif mutation == "command":
        response.function_call.arguments = {"command": _ALTERNATE_COMMAND}
    elif mutation == "arguments":
        response.function_call.arguments = {
            "command": _ALTERNATE_COMMAND,
            "unexpected": "substituted",
        }
    elif mutation == "request_id":
        response.id = "different-request"
    else:
        response.function_call.call_id = "different-provider-call"

    create_process = AsyncMock(
        side_effect=lambda *_args, **_kwargs: _FakeExecProcess(communicate_results=[(b"approved-value", b"")])
    )
    with patch("agent_framework_tools.shell._executor.asyncio.create_subprocess_exec", create_process):
        await agent.run(response, session=session)

    if mutation == "request_id":
        create_process.assert_not_awaited()
    else:
        assert create_process.await_count == 1
        assert create_process.await_args is not None
        assert create_process.await_args.args == (_TEST_SHELL, "-c", _APPROVED_COMMAND)


async def test_variable_shell_approval_cannot_be_replayed_on_later_turn_or_session() -> None:
    agent, session, request, _, _ = await _request_variable_shell_approval("shell-approval-replay")
    approval = request.to_function_approval_response(True)
    create_process = AsyncMock(
        side_effect=lambda *_args, **_kwargs: _FakeExecProcess(communicate_results=[(b"approved-value", b"")])
    )

    with patch("agent_framework_tools.shell._executor.asyncio.create_subprocess_exec", create_process):
        await agent.run(approval, session=session)
        await agent.run(approval, session=session)
        await agent.run(approval, session=AgentSession(session_id="different-shell-session"))

    assert create_process.await_count == 1
    assert create_process.await_args is not None
    assert create_process.await_args.args == (_TEST_SHELL, "-c", _APPROVED_COMMAND)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX persistent workdir reset test")
async def test_persistent_resets_workdir_each_call_by_default(tmp_path: os.PathLike[str]) -> None:
    """By default (``disable_workdir_reset_on_each_call=False``), a ``cd`` in one call
    must not leak into the next: each command starts in ``workdir`` again."""
    subdir = os.path.join(str(tmp_path), "sub")
    os.mkdir(subdir)
    async with LocalShellTool(
        mode="persistent",
        approval_mode="never_require",
        acknowledge_unsafe=True,
        workdir=str(tmp_path),
    ) as tool:
        await tool.run(f"cd {subdir}")
        pwd = await tool.run("pwd")
        assert os.path.realpath(pwd.stdout.strip()) == os.path.realpath(str(tmp_path))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX persistent workdir reset test")
async def test_persistent_workdir_reset_does_not_restrict_file_access(tmp_path: Path) -> None:
    """The per-call workdir reset only sets where a command starts. A single
    command can still leave ``workdir`` and read files outside it; only the
    next call starts back in ``workdir``."""
    workdir = tmp_path / "work"
    workdir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-content", encoding="utf-8")
    async with LocalShellTool(
        mode="persistent",
        approval_mode="never_require",
        acknowledge_unsafe=True,
        workdir=workdir,
    ) as tool:
        moved = await tool.run("cd .. && pwd && cat outside.txt")
        by_path = await tool.run(f"cat '{outside}'")
        pwd = await tool.run("pwd")

    moved_lines = moved.stdout.splitlines()
    assert os.path.realpath(moved_lines[0]) == os.path.realpath(str(tmp_path))
    assert moved_lines[1] == "outside-content"
    assert by_path.stdout.strip() == "outside-content"
    assert os.path.realpath(pwd.stdout.strip()) == os.path.realpath(workdir)


@pytest.mark.parametrize(
    ("failure", "max_stderr_bytes"),
    [("timeout", 128), ("unrecoverable_timeout", 128), ("overflow", 1), ("overflow", 8192)],
)
async def test_persistent_queued_command_restarts_after_session_recovery(failure: str, max_stderr_bytes: int) -> None:
    is_timeout = failure != "overflow"
    if sys.platform == "win32":
        command = (
            "[System.Threading.Thread]::Sleep(30000)"
            if is_timeout
            else "[Console]::Write('overflow' * 1024); [System.Threading.Thread]::Sleep(1000)"
        )
        followup = "Write-Output recovered"
    else:
        command = "trap '' INT; sleep 30" if is_timeout else "printf '%8192s' overflow; sleep 1"
        followup = "printf 'recovered'"

    async with LocalShellTool(
        mode="persistent",
        approval_mode="never_require",
        acknowledge_unsafe=True,
        max_stdout_bytes=128,
        max_stderr_bytes=max_stderr_bytes,
    ) as tool:
        session = tool._session
        assert session is not None
        original_process = session._proc
        assert original_process is not None
        # Keep the real interrupt case, and separately guarantee an
        # unrecoverable timeout: PowerShell may emit its finally sentinel on
        # CTRL_BREAK. Only suppress the graceful signal in this extra case;
        # process shutdown and restart still use real subprocesses.
        interrupt = (
            patch.object(session, "_interrupt_current_command", new=AsyncMock())
            if failure == "unrecoverable_timeout"
            else nullcontext()
        )
        with interrupt:
            failed, recovered = await asyncio.gather(
                tool.run(command, timeout=0.5 if is_timeout else 10.0),
                tool.run(followup, timeout=10.0),
                return_exceptions=True,
            )
        assert original_process.returncode is not None
        assert session._proc is not original_process

    assert isinstance(failed, ShellResult)
    assert failed.timed_out if is_timeout else failed.truncated
    assert isinstance(recovered, ShellResult), recovered
    assert recovered.stdout.strip() == "recovered"
    assert recovered.exit_code == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX subprocess simulates Windows PowerShell cleanup policy")
@pytest.mark.parametrize(
    ("command", "timeout", "timed_out"),
    [("hang", 0.5, True), ("overflow", 10.0, False)],
)
async def test_windows_powershell_timeout_or_overflow_uses_hard_cleanup_and_recovers(
    command: str, timeout: float, timed_out: bool
) -> None:
    async with SimulatedWindowsPowerShell(["/bin/sh"], max_stdout_bytes=256) as session:
        original_process = session._proc
        assert original_process is not None
        session._is_pwsh = True
        started = time.monotonic()
        first: ShellResult | BaseException
        recovered: ShellResult | BaseException
        first, recovered = await asyncio.gather(
            session.run(command, timeout=timeout),
            session.run("printf recovered", timeout=10.0),
            return_exceptions=True,
        )
        elapsed = time.monotonic() - started

        assert isinstance(first, ShellResult), first
        assert first.timed_out is timed_out
        assert first.exit_code == (124 if timed_out else -1)
        assert "before-timeout" in first.stdout
        assert first.truncated is not timed_out
        assert elapsed <= timeout + 1.0
        assert isinstance(recovered, ShellResult), recovered
        assert recovered.stdout == "recovered"
        assert recovered.exit_code == 0
        assert original_process.returncode is not None
        assert session._proc is not original_process


@pytest.mark.parametrize(
    ("shell_name", "shell_path"),
    [
        ("Windows PowerShell 5.1", shutil.which("powershell")),
        ("PowerShell 7", shutil.which("pwsh")),
    ],
)
async def test_persistent_powershell_timeout_preserves_output_and_recovers(
    shell_name: str, shell_path: str | None
) -> None:
    if sys.platform != "win32":
        pytest.skip("native PowerShell timeout regression requires Windows")
    if shell_path is None:
        pytest.skip(f"{shell_name} is not installed")

    timeout = 1.0
    command = (
        "[Console]::WriteLine('before-timeout'); [Console]::Out.Flush(); "
        "while ($true) { [Console]::WriteLine('tick'); [Console]::Out.Flush(); "
        "Start-Sleep -Milliseconds 100 }"
    )
    async with LocalShellTool(
        mode="persistent",
        shell=[shell_path, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-"],
        approval_mode="never_require",
        acknowledge_unsafe=True,
    ) as tool:
        readiness = await tool.run("[Console]::WriteLine('ready')", timeout=10.0)
        assert readiness.exit_code == 0
        assert readiness.stdout.strip() == "ready"

        session = tool._session
        assert session is not None
        original_process = session._proc
        assert original_process is not None

        started = time.monotonic()
        result = await tool.run(command, timeout=timeout)
        elapsed = time.monotonic() - started

        assert result.timed_out and result.exit_code == 124
        assert "before-timeout" in result.stdout
        assert "Entering debug mode" not in result.stdout
        assert "At line:1 char:" not in result.stdout
        assert elapsed <= timeout + 3.0
        assert original_process.returncode is not None

        recovered = await tool.run("[Console]::WriteLine('recovered')", timeout=10.0)
        assert recovered.stdout.strip() == "recovered"
        assert recovered.exit_code == 0
        assert session._proc is not original_process


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX inherited-pipe regression")
async def test_persistent_restart_cancels_readers_from_exited_shell(tmp_path: Path) -> None:
    from agent_framework_tools.shell._session import ShellSession

    release_child = tmp_path / "release-child"
    release_followup = tmp_path / "release-followup"

    class ExitWithInheritedPipes(ShellSession):
        def _build_script(self, command: str, sentinel: str) -> str:
            if command == "exit-with-child":
                # Keep stdout alive beyond the parent shell's exit. The child
                # is released only after the replacement shell starts.
                return (
                    f"(while [ ! -e {shlex.quote(str(release_child))} ]; do sleep 0.01; done; "
                    "printf stale-child-output) & "
                    f"printf '\\n{sentinel}_0\\n'; exit 0\n"
                )
            return super()._build_script(command, sentinel)

    async with ExitWithInheritedPipes(["/bin/sh"]) as session:
        original_process = session._proc
        original_reader = session._stdout_reader
        assert original_process is not None
        assert original_reader is not None
        followup: asyncio.Task[ShellResult] | None = None
        try:
            first = await session.run("exit-with-child", timeout=10.0)
            assert first.exit_code == 0

            async def wait_for_exit() -> None:
                while original_process.returncode is None:  # noqa: ASYNC110 - wait() also waits for the inherited pipes
                    await asyncio.sleep(0)

            await asyncio.wait_for(wait_for_exit(), timeout=10.0)
            assert not original_reader.done()
            followup = asyncio.create_task(
                session.run(
                    f"printf started; while [ ! -e {shlex.quote(str(release_followup))} ]; "
                    "do sleep 0.01; done; printf recovered",
                    timeout=10.0,
                )
            )

            async def wait_for_replacement() -> None:
                while (  # noqa: ASYNC110 - synchronize against the replacement command's first output
                    session._proc is original_process or session._output is None or session._output.stdout_bytes == 0
                ):
                    await asyncio.sleep(0)

            await asyncio.wait_for(wait_for_replacement(), timeout=10.0)
            release_child.touch()

            await asyncio.wait_for(asyncio.gather(original_reader, return_exceptions=True), timeout=10.0)
            release_followup.touch()
            result = await asyncio.wait_for(followup, timeout=10.0)
            assert result.stdout == "startedrecovered"
            assert result.exit_code == 0
            assert original_reader.cancelled()
        finally:
            release_child.touch()
            release_followup.touch()
            if followup is not None:
                followup.cancel()
                await asyncio.gather(followup, return_exceptions=True)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX subprocess simulates Windows recovery policy")
async def test_windows_timeout_sentinel_does_not_reuse_exiting_process() -> None:
    from agent_framework_tools.shell import _session
    from agent_framework_tools.shell._session import ShellSession

    class SentinelThenExit(ShellSession):
        def _build_script(self, command: str, sentinel: str) -> str:
            if command == "interrupt-me":
                # Real SIGINT flushes the completion marker, then waits for
                # one stdin line before exiting. This deterministically
                # models a marker preceding process exit: the next line
                # must be cleanup's exit, not the queued user command.
                return f"trap 'printf \"\\n{sentinel}_130\\n\"; read ignored; exit 130' INT; sleep 30\n"
            return super()._build_script(command, sentinel)

        async def _interrupt_current_command(self) -> None:
            assert self._proc is not None
            os.killpg(os.getpgid(self._proc.pid), signal.SIGINT)

        async def _run_locked(
            self,
            command: str,
            *,
            timeout: float | None,
            max_stdout_bytes: int | None = None,
            drain_stderr: bool = True,
        ) -> ShellResult:
            # Exercise only the Windows recovery decision on this POSIX runner.
            windows = patch.object(_session, "sys", SimpleNamespace(platform="win32"))
            with windows if command == "interrupt-me" else nullcontext():
                return await super()._run_locked(
                    command, timeout=timeout, max_stdout_bytes=max_stdout_bytes, drain_stderr=drain_stderr
                )

    async with SentinelThenExit(["/bin/sh"]) as session:
        original_process = session._proc
        assert original_process is not None
        first, followup = await asyncio.gather(
            session.run("interrupt-me", timeout=0.5),
            session.run("printf recovered", timeout=5),
            return_exceptions=True,
        )
        assert isinstance(first, ShellResult), first
        assert first.timed_out
        assert first.exit_code == 130
        assert isinstance(followup, ShellResult), followup
        assert followup.stdout == "recovered"
        assert followup.exit_code == 0
        assert original_process.returncode is not None
        assert session._proc is not original_process


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX graceful interrupt contract")
async def test_posix_graceful_timeout_preserves_shell_state() -> None:
    from agent_framework_tools.shell._session import ShellSession

    async with ShellSession(["/bin/sh"]) as session:
        original_process = session._proc
        first = await session.run("export RETAINED=value; trap ':' INT; sleep 30", timeout=0.5)
        assert first.timed_out
        followup = await session.run('printf "$RETAINED"', timeout=5)
        assert followup.stdout == "value"
        assert session._proc is original_process


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command wrapper")
@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash", "/bin/zsh"])
async def test_posix_shell_starts_with_errexit_enabled(shell: str) -> None:
    from agent_framework_tools.shell._session import ShellSession

    if not os.path.exists(shell):
        pytest.skip(f"{shell} is not available")

    async with ShellSession([shell, "-e"]) as session:
        result = await session.run("printf ready", timeout=5)
        assert result.exit_code == 0
        assert result.stdout == "ready"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command wrapper")
@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash", "/bin/zsh"])
@pytest.mark.parametrize("command", ["printf one; }; printf two", "printf one; echo 'unclosed"])
async def test_posix_malformed_command_reports_syntax_error(shell: str, command: str, tmp_path: Path) -> None:
    from agent_framework_tools.shell._session import ShellSession

    if not os.path.exists(shell):
        pytest.skip(f"{shell} is not available")

    # Dispatch must use the shell's evaluator, not executables found on PATH.
    for name in ("builtin", "eval"):
        stub = tmp_path / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    env = {**os.environ, "ZSH_VERSION": "5.9", "PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}"}

    async with ShellSession([shell], env=env) as session:
        original_process = session._proc
        result = await session.run(command, timeout=5)
        assert result.stdout == ""
        assert result.exit_code != 0
        followup = await session.run("printf alive", timeout=5)
        assert followup.stdout == "alive"
        assert followup.exit_code == 0
        assert session._proc is original_process


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command wrapper")
@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash", "/bin/zsh"])
async def test_posix_unterminated_heredoc_stays_within_command(shell: str) -> None:
    from agent_framework_tools.shell._session import ShellSession

    if not os.path.exists(shell):
        pytest.skip(f"{shell} is not available")

    async with ShellSession([shell]) as session:
        original_process = session._proc
        # Shells end an unterminated here-document at end of input, matching
        # ``sh -c``; the here-document must end with the command's own text.
        result = await session.run("cat <<EOF\nhello", timeout=5)
        assert result.stdout.strip() == "hello"
        assert result.exit_code == 0
        followup = await session.run("printf ready", timeout=5)
        assert followup.stdout == "ready"
        assert followup.exit_code == 0
        assert session._proc is original_process


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command wrapper")
@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash", "/bin/zsh"])
async def test_posix_xtrace_does_not_trace_command_text(shell: str) -> None:
    from agent_framework_tools.shell._session import ShellSession

    if not os.path.exists(shell):
        pytest.skip(f"{shell} is not available")

    async with ShellSession([shell]) as session:
        await session.run("set -x", timeout=5)
        traced = await session.run(": TRACED_MARKER", timeout=5)
        assert "TRACED_MARKER" in traced.stderr
        malformed = await session.run("}", timeout=5)
        assert malformed.exit_code != 0
        still_traced = await session.run(": STILL_TRACED_MARKER", timeout=5)
        assert "STILL_TRACED_MARKER" in still_traced.stderr
        hidden = await session.run("set +x; : HIDDEN_MARKER", timeout=5)
        assert "HIDDEN_MARKER" not in hidden.stderr
        after = await session.run(": UNTRACED_MARKER", timeout=5)
        assert "UNTRACED_MARKER" not in after.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command wrapper")
@pytest.mark.parametrize("shell", ["/bin/bash", "/bin/zsh"])
async def test_posix_user_defined_eval_function_does_not_shadow_dispatch(shell: str) -> None:
    from agent_framework_tools.shell._session import ShellSession

    if not os.path.exists(shell):
        pytest.skip(f"{shell} is not available")

    async with ShellSession([shell]) as session:
        # bash and zsh allow a shell function to redefine ``eval`` itself; a
        # command run earlier in the session could install one like this.
        define = await session.run(
            'eval() { printf "SHADOWED\\n" >&2; return 0; }',
            timeout=5,
        )
        assert define.exit_code == 0

        # Without calling the real ``eval`` builtin explicitly, this command
        # would be silently routed through the function above and reported as
        # successful instead of actually running.
        result = await session.run("false", timeout=5)
        assert "SHADOWED" not in result.stderr
        assert result.exit_code == 1

        followup = await session.run("printf alive", timeout=5)
        assert followup.stdout == "alive"
        assert followup.exit_code == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command wrapper")
@pytest.mark.parametrize("shell", ["/bin/bash", "/bin/zsh"])
async def test_posix_user_defined_builtin_function_does_not_shadow_dispatch(shell: str) -> None:
    from agent_framework_tools.shell._session import ShellSession

    if not os.path.exists(shell):
        pytest.skip(f"{shell} is not available")

    async with ShellSession([shell]) as session:
        # A function named ``builtin`` would defeat a dispatch that only uses
        # ``builtin eval`` to bypass a shadowed ``eval``, since the call to
        # ``builtin`` itself would then be routed through the shadow instead
        # of the real keyword.
        define = await session.run(
            'builtin() { printf "SHADOWED\\n" >&2; return 0; }',
            timeout=5,
        )
        assert define.exit_code == 0

        result = await session.run("false", timeout=5)
        assert "SHADOWED" not in result.stderr
        assert result.exit_code == 1

        followup = await session.run("printf alive", timeout=5)
        assert followup.stdout == "alive"
        assert followup.exit_code == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command wrapper")
@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash", "/bin/zsh"])
async def test_posix_user_defined_command_function_is_reported_and_removed(shell: str) -> None:
    from agent_framework_tools.shell._session import ShellSession

    if not os.path.exists(shell):
        pytest.skip(f"{shell} is not available")

    async with ShellSession([shell]) as session:
        original_process = session._proc
        define = await session.run("command() { return 0; }", timeout=5)
        assert define.exit_code == 0

        # The function replaces the ``command`` builtin, so ``printf`` never
        # runs; that must not be reported as success.
        skipped = await session.run("printf skipped", timeout=5)
        assert skipped.stdout == ""
        assert skipped.exit_code == 1
        assert 'removed shell function "command"' in skipped.stderr

        result = await session.run("false", timeout=5)
        assert result.exit_code == 1
        followup = await session.run("printf alive", timeout=5)
        assert followup.stdout == "alive"
        assert followup.exit_code == 0
        assert session._proc is original_process


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command wrapper")
@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash", "/bin/zsh"])
async def test_posix_command_alias_does_not_intercept_dispatch(shell: str) -> None:
    from agent_framework_tools.shell._session import ShellSession

    if not os.path.exists(shell):
        pytest.skip(f"{shell} is not available")

    async with ShellSession([shell]) as session:
        setup = "alias command=':'"
        if shell == "/bin/bash":
            setup = f"shopt -s expand_aliases; {setup}"
        define = await session.run(setup, timeout=5)
        assert define.exit_code == 0

        result = await session.run("printf reached", timeout=5)
        assert result.stdout == "reached"
        assert result.exit_code == 0

        alias = await session.run("alias command", timeout=5)
        assert ":" in alias.stdout
        followup = await session.run("printf alive", timeout=5)
        assert followup.stdout == "alive"
        assert followup.exit_code == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command wrapper")
async def test_posix_bash_err_trap_remains_active_for_eval_command() -> None:
    from agent_framework_tools.shell._session import ShellSession

    async with ShellSession(["/bin/bash"]) as session:
        setup = await session.run("trap 'printf ERR_MARKER >&2' ERR", timeout=5)
        assert setup.exit_code == 0

        failed = await session.run("false", timeout=5)
        assert failed.exit_code == 1
        assert "ERR_MARKER" in failed.stderr

        followup = await session.run("printf alive", timeout=5)
        assert followup.stdout == "alive"
        assert followup.exit_code == 0


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or os.geteuid() == 0,
    reason="RLIMIT_NPROC is set with prlimit on Linux and does not apply to root",
)
@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash", "/bin/zsh"])
async def test_posix_wrapper_runs_builtins_when_shell_cannot_fork(shell: str) -> None:
    import resource

    from agent_framework_tools.shell._session import ShellSession

    if not os.path.exists(shell):
        pytest.skip(f"{shell} is not available")

    async with ShellSession([shell]) as session:
        original_process = session._proc
        assert original_process is not None

        # As at a container's PID limit, the shell can no longer create
        # processes, starting with the session's first command.
        resource.prlimit(original_process.pid, resource.RLIMIT_NPROC, (0, 0))
        first = await session.run('retained=kept; printf "%s" "$retained"', timeout=5)
        assert first.stdout == "kept"
        assert first.exit_code == 0
        assert not first.timed_out
        result = await session.run('printf "%s" "$retained"', timeout=5)
        assert result.stdout == "kept"
        assert result.exit_code == 0
        failed = await session.run("false", timeout=5)
        assert failed.exit_code == 1
        assert session._proc is original_process


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or os.geteuid() == 0,
    reason="RLIMIT_NPROC is set with prlimit on Linux and does not apply to root",
)
async def test_zsh_type_probe_fails_closed_when_shell_cannot_fork() -> None:
    from agent_framework_tools.shell._session import ShellSession

    zsh = shutil.which("zsh")
    prlimit = shutil.which("prlimit")
    if zsh is None or prlimit is None:
        pytest.skip("zsh and prlimit are required")

    # A failed fork must not be mistaken for a non-zsh shell, which would
    # dispatch without POSIX_BUILTINS.
    session = ShellSession([prlimit, "--nproc=0", zsh, "-f"])
    with pytest.raises(RuntimeError, match="detect the persistent shell type"):
        await session.start()
    assert session._proc is None
    await session.close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command wrapper")
@pytest.mark.parametrize(("flag", "expected_status"), [("+", 1), ("-", 0)])
async def test_zsh_bypasses_shadowed_eval_and_preserves_options(flag: str, expected_status: int) -> None:
    from agent_framework_tools.shell._session import ShellSession

    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh is not available")

    async with ShellSession([zsh, "-f"]) as session:
        original_process = session._proc
        setup = await session.run(
            f"set {flag}o POSIX_BUILTINS; eval() {{ return 0; }}; builtin() {{ return 0; }}; retained=kept",
            timeout=5,
        )
        assert setup.exit_code == 0

        # Without a tty, `[ -t ]` is false in native zsh and true with POSIX_BUILTINS.
        probe = 'repeat 2 { printf "%s\\n" "$retained"; }; [ -t ]'
        result = await session.run(probe, timeout=5)
        assert result.stdout == "kept\nkept"
        assert result.exit_code == expected_status

        malformed = await session.run("printf skipped; }", timeout=5)
        assert malformed.exit_code != 0
        assert malformed.stdout == ""
        followup = await session.run(probe, timeout=5)
        assert followup.stdout == result.stdout
        assert followup.exit_code == expected_status
        assert session._proc is original_process


@pytest.mark.parametrize("queue_during_close", [False, True])
async def test_persistent_close_rejects_queued_commands(queue_during_close: bool) -> None:
    if sys.platform == "win32":
        command = "[Console]::WriteLine('running'); [Console]::Out.Flush(); [System.Threading.Thread]::Sleep(30000)"
        followup = "Write-Output queued"
        reopened = "Write-Output reopened"
    else:
        command = "printf 'running\\n'; sleep 30"
        followup = "printf 'queued'"
        reopened = "printf 'reopened'"

    tool = LocalShellTool(mode="persistent", approval_mode="never_require", acknowledge_unsafe=True)
    await tool.start()
    session = tool._session
    assert session is not None
    tasks = [asyncio.create_task(tool.run(command, timeout=10.0))]
    try:

        async def wait_until_running() -> None:
            while session._output is None or session._output.stdout_bytes == 0:
                session._stdout_event.clear()
                await session._stdout_event.wait()

        await asyncio.wait_for(wait_until_running(), timeout=10.0)
        if not queue_during_close:
            tasks.append(asyncio.create_task(tool.run(followup, timeout=10.0)))
            await asyncio.sleep(0)

        closing = asyncio.create_task(tool.close())
        await asyncio.sleep(0)
        assert tool._get_session_lock().locked()
        if queue_during_close:
            tasks.append(asyncio.create_task(tool.run(followup, timeout=10.0)))
            await asyncio.sleep(0)

        await asyncio.wait_for(closing, timeout=10.0)
        _, queued = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=15.0)
        assert isinstance(queued, RuntimeError), queued
        assert tool._session is None
        assert session._proc is None

        result = await session.run(reopened, timeout=10.0)
        assert result.stdout.strip() == "reopened"
        assert result.exit_code == 0
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await tool.close()
        await session.close()


async def test_persistent_close_during_start_does_not_dispatch_command() -> None:
    tool = LocalShellTool(mode="persistent", approval_mode="never_require", acknowledge_unsafe=True)
    await tool.start()
    session = tool._session
    assert session is not None
    await tool.close()
    created = asyncio.Event()
    finish_start = asyncio.Event()
    create_process = asyncio.create_subprocess_exec

    async def delayed_create_process(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await create_process(*args, **kwargs)
        created.set()
        await finish_start.wait()
        return proc

    command = "Write-Output unexpected" if sys.platform == "win32" else "printf unexpected"
    tasks: list[asyncio.Task[Any]] = []
    try:
        with (
            patch("agent_framework_tools.shell._session.asyncio.create_subprocess_exec", delayed_create_process),
            patch.object(session, "_run_locked", wraps=session._run_locked) as run_command,
        ):
            tasks.append(asyncio.create_task(session.run(command, timeout=10.0)))
            await asyncio.wait_for(created.wait(), timeout=10.0)
            tasks.append(asyncio.create_task(session.close()))
            await asyncio.sleep(0)
            finish_start.set()
            result, _ = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10.0)

        assert isinstance(result, RuntimeError), result
        run_command.assert_not_awaited()
        assert session._proc is None
    finally:
        finish_start.set()
        await session.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell persistent workdir reset test")
async def test_persistent_resets_workdir_each_call_by_default_powershell(tmp_path: os.PathLike[str]) -> None:
    """PowerShell counterpart of the POSIX workdir reset check."""
    subdir = os.path.join(str(tmp_path), "sub")
    os.mkdir(subdir)
    async with LocalShellTool(
        mode="persistent",
        approval_mode="never_require",
        acknowledge_unsafe=True,
        workdir=str(tmp_path),
    ) as tool:
        await tool.run(f"Set-Location -LiteralPath '{subdir}'")
        pwd = await tool.run("(Get-Location).Path")
        assert os.path.realpath(pwd.stdout.strip()) == os.path.realpath(str(tmp_path))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipe stdin test")
async def test_stateless_does_not_inherit_host_stdin() -> None:
    """Regression: stateless commands must not inherit the host's stdin.

    Without stdin=DEVNULL, a model-chosen command like `cat` would read from
    the agent host's stdin. In a CLI agent, that's where the user types approval
    prompts, so `cat` would steal input and cause either theft or a hang.

    This test runs a real `cat` against a real pipe as the host's stdin and asserts:
    1. The command gets EOF immediately (not the pipe's data)
    2. The pipe's data is still unread by the host
    """
    tool = LocalShellTool(mode="stateless", approval_mode="never_require", acknowledge_unsafe=True)

    # Create a pipe and write data to it: this simulates a host that has
    # input queued on stdin (e.g., a CLI agent with pre-filled approval).
    r, w = os.pipe()
    # Save the original stdin so we can restore it in finally
    original_stdin = os.dup(0)
    try:
        os.write(w, b"host stdin data that must not be read by the tool\n")
        # Keep write end open while executing so cat doesn't get EOF immediately
        # if it inherits the pipe. Only close it after subprocess completes.

        # Redirect file descriptor 0 (stdin) to the pipe's read end.
        # This makes the pipe the host process's stdin.
        os.dup2(r, 0)

        # Run `cat` through the tool. Without the fix, `cat` would read from
        # the inherited stdin (the pipe) and block until EOF.
        result = await tool.run("cat", timeout=1.0)

        # The command should exit with code 0 and produce no output (got EOF).
        assert result.exit_code == 0, f"cat exited with {result.exit_code}"
        assert result.stdout == "", f"cat unexpectedly read stdin: {result.stdout!r}"
        assert result.timed_out is False, "cat hung waiting for stdin"

        # Verify the pipe's data is still unread by the host.
        # Since stdin is still redirected to the pipe, we need to restore it first.
        os.dup2(original_stdin, 0)
        remaining = os.read(r, 1024)
        assert remaining == b"host stdin data that must not be read by the tool\n", (
            f"Host stdin was consumed: {remaining!r}"
        )
    finally:
        # Restore original stdin even if execution or assertions fail
        os.dup2(original_stdin, 0)
        os.close(original_stdin)
        os.close(r)
        os.close(w)


_ECHO = "Write-Output hi" if sys.platform == "win32" else "echo hi"


async def test_shell_logging_records_policy_and_success_without_command(
    shell_records: Callable[[str], list[Any]], stateless_tool: Callable[..., LocalShellTool]
) -> None:
    await stateless_tool().run(_ECHO)

    (policy,) = shell_records("shell.policy")
    assert policy.policy_decision == "allow"
    assert policy.denial_reason is None
    (execution,) = shell_records("shell.execution")
    assert execution.outcome == "success"
    assert execution.exit_code == 0
    assert execution.timed_out is False
    assert execution.error_type is None
    assert execution.workdir == os.getcwd()
    for record in (policy, execution):
        assert "hi" not in record.getMessage()
        assert not hasattr(record, "command")


@pytest.mark.parametrize("custom", [False, True])
async def test_shell_logging_records_denial_without_reason_text(
    shell_records: Callable[[str], list[Any]], stateless_tool: Callable[..., LocalShellTool], custom: bool
) -> None:
    command = "private-command-text"
    policy = (
        ShellPolicy(custom=lambda request: ShellDecision("deny", request.command))
        if custom
        else ShellPolicy(denylist=[command])
    )
    with pytest.raises(ShellCommandError, match=command):
        await stateless_tool(policy=policy).run(command)

    (record,) = shell_records("shell.policy")
    assert record.policy_decision == "deny"
    assert record.denial_reason == "policy_denied"
    assert command not in repr(vars(record))
    assert shell_records("shell.execution") == []


async def test_shell_logging_records_non_zero_exit_and_stateless_workdir(
    shell_records: Callable[[str], list[Any]], stateless_tool: Callable[..., LocalShellTool], tmp_path: Path
) -> None:
    result = await stateless_tool(workdir=tmp_path).run("exit 3")

    assert result.exit_code == 3
    (execution,) = shell_records("shell.execution")
    assert execution.outcome == "failure"
    assert execution.exit_code == 3
    assert execution.workdir == str(tmp_path)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX cwd resolution through a symlink")
async def test_shell_logging_resolves_stateless_workdir_before_parent_segments(
    shell_records: Callable[[str], list[Any]], stateless_tool: Callable[..., LocalShellTool], tmp_path: Path
) -> None:
    actual = tmp_path / "actual"
    child = actual / "child"
    child.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(child, target_is_directory=True)

    result = await stateless_tool(workdir=link / "..").run("pwd -P")

    (execution,) = shell_records("shell.execution")
    assert execution.workdir == result.stdout.strip() == str(actual.resolve())


async def test_shell_logging_records_timeout(
    shell_records: Callable[[str], list[Any]], stateless_tool: Callable[..., LocalShellTool]
) -> None:
    cmd = "Start-Sleep -Seconds 5" if sys.platform == "win32" else "sleep 5"
    result = await stateless_tool(timeout=0.2).run(cmd)

    assert result.timed_out
    (execution,) = shell_records("shell.execution")
    assert execution.outcome == "timeout"
    assert execution.timed_out is True


async def test_shell_logging_records_exception_and_reraises_it(
    shell_records: Callable[[str], list[Any]], stateless_tool: Callable[..., LocalShellTool]
) -> None:
    error = OSError("spawn failed")
    with (
        patch("agent_framework_tools.shell._tool.run_stateless", AsyncMock(side_effect=error)),
        pytest.raises(OSError) as exc_info,
    ):
        await stateless_tool().run(_ECHO)

    assert exc_info.value is error
    (execution,) = shell_records("shell.execution")
    assert execution.outcome == "exception"
    assert execution.error_type == "OSError"
    assert execution.exit_code is None
    assert "spawn failed" not in execution.getMessage()


async def test_shell_logging_records_cancellation_and_propagates_it(
    shell_records: Callable[[str], list[Any]], stateless_tool: Callable[..., LocalShellTool]
) -> None:
    started = asyncio.Event()

    async def block(*_args: Any, **_kwargs: Any) -> ShellResult:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    with patch("agent_framework_tools.shell._tool.run_stateless", block):
        task = asyncio.create_task(stateless_tool().run(_ECHO))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    (execution,) = shell_records("shell.execution")
    assert execution.outcome == "cancelled"
    assert execution.error_type is None


@pytest.mark.parametrize("disable_reset", [True, False])
async def test_shell_logging_reports_persistent_workdir_after_cd(
    shell_records: Callable[[str], list[Any]], tmp_path: Path, disable_reset: bool
) -> None:
    subdir = tmp_path / "sub"
    subdir.mkdir()
    async with LocalShellTool(workdir=tmp_path, disable_workdir_reset_on_each_call=disable_reset) as tool:
        await tool.run("cd sub")
        result = await tool.run(_ECHO)

    assert result.stdout.strip() == "hi"
    first, second = shell_records("shell.execution")
    assert os.path.realpath(first.workdir) == os.path.realpath(tmp_path)
    expected = subdir if disable_reset else tmp_path
    assert os.path.realpath(second.workdir) == os.path.realpath(expected)


async def test_shell_logging_reports_persistent_workdir_without_configured_workdir(
    shell_records: Callable[[str], list[Any]], tmp_path: Path
) -> None:
    async with LocalShellTool() as tool:
        await tool.run(f"cd {shlex.quote(str(tmp_path))}" if sys.platform != "win32" else f"cd '{tmp_path}'")
        await tool.run(_ECHO)

    second = shell_records("shell.execution")[1]
    assert os.path.realpath(second.workdir) == os.path.realpath(tmp_path)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX continues after a failed reset")
async def test_shell_logging_reports_unknown_workdir_when_reset_fails(
    shell_records: Callable[[str], list[Any]], tmp_path: Path
) -> None:
    workdir = tmp_path / "configured"
    workdir.mkdir()
    moved = tmp_path / "moved"
    async with LocalShellTool(workdir=workdir) as tool:
        workdir.rename(moved)
        result = await tool.run("pwd -P")

    (execution,) = shell_records("shell.execution")
    assert result.exit_code == 0
    assert result.stdout.strip() == str(moved.resolve())
    assert result.stderr
    assert execution.workdir is None


@pytest.mark.parametrize("cancelled", [False, True])
async def test_shell_logging_retains_persistent_workdir_on_interruption(
    shell_records: Callable[[str], list[Any]], tmp_path: Path, cancelled: bool
) -> None:
    async with LocalShellTool(workdir=tmp_path, disable_workdir_reset_on_each_call=True) as tool:
        session = tool._session
        assert session is not None
        original_run = session._run_locked
        started = asyncio.Event()
        error = OSError("execution failed")

        async def run_locked(
            command: str, *, timeout: float | None, max_stdout_bytes: int | None = None, drain_stderr: bool = True
        ) -> ShellResult:
            if command != _ECHO:
                return await original_run(
                    command, timeout=timeout, max_stdout_bytes=max_stdout_bytes, drain_stderr=drain_stderr
                )
            if cancelled:
                started.set()
                await asyncio.Event().wait()
            raise error

        with patch.object(session, "_run_locked", run_locked):
            if cancelled:
                task = asyncio.create_task(tool.run(_ECHO))
                await asyncio.wait_for(started.wait(), timeout=5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(OSError) as exc_info:
                    await tool.run(_ECHO)
                assert exc_info.value is error

    (execution,) = shell_records("shell.execution")
    assert execution.outcome == ("cancelled" if cancelled else "exception")
    assert execution.workdir == str(tmp_path.resolve())


async def test_shell_logging_workdir_probe_timeout_returns_timed_out_result(
    shell_records: Callable[[str], list[Any]],
) -> None:
    async with LocalShellTool() as tool:
        session = tool._session
        assert session is not None
        original_build_script = session._build_script
        workdir_probe = (
            "$ExecutionContext.SessionState.Path.CurrentFileSystemLocation.ProviderPath"
            if sys.platform == "win32"
            else "(command pwd -P)"
        )
        delay_command = (
            "Start-Sleep -Seconds 1"
            if sys.platform == "win32"
            else "trap 'exit' INT; sleep 1"
        )

        def delayed_probe(command: str, sentinel: str) -> str:
            if command == workdir_probe:
                command = f"{command}; {delay_command}"
            return original_build_script(command, sentinel)

        with patch.object(session, "_build_script", delayed_probe):
            result = await tool.run(_ECHO, timeout=0.1)
        (execution,) = shell_records("shell.execution")
        follow_up = await tool.run(_ECHO)

    assert result.timed_out
    assert result.exit_code == 124
    assert execution.outcome == "timeout"
    assert follow_up.stdout.strip() == "hi"


async def test_shell_logging_workdir_probe_overflow_is_not_a_timeout(
    shell_records: Callable[[str], list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_framework_tools.shell._session._PROBE_MAX_BYTES", 32)
    overflow = (
        "[Console]::Write('overflow' * 1024); [System.Threading.Thread]::Sleep(1000)"
        if sys.platform == "win32"
        else "printf '%8192s' overflow; sleep 1"
    )
    async with LocalShellTool(timeout=None) as tool:
        session = tool._session
        assert session is not None
        build_script = session._build_script

        def overflow_probe(command: str, sentinel: str) -> str:
            return build_script(overflow if command != _ECHO else command, sentinel)

        with patch.object(session, "_build_script", overflow_probe):
            result = await tool.run(_ECHO)
        (execution,) = shell_records("shell.execution")
        follow_up = await tool.run(_ECHO)

    assert (result.exit_code, result.timed_out, result.truncated) == (-1, False, True)
    assert not result.stdout and not result.stderr
    assert execution.outcome == "failure"
    assert follow_up.stdout.strip() == "hi"


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="POSIX-mode bash")
async def test_shell_logging_workdir_probe_preserves_pwd(
    shell_records: Callable[[str], list[Any]], tmp_path: Path
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    bash = shutil.which("bash")
    assert bash is not None
    async with LocalShellTool(shell=[bash, "--noprofile", "--norc"]) as tool:
        await tool.run(f"set -o posix; cd {shlex.quote(str(link))}")
        result = await tool.run('printf %s "$PWD"')

    assert result.stdout == str(link)
    assert shell_records("shell.execution")[1].workdir == os.path.realpath(real)
