# agent-framework-tools

Beta built-in tools for the Microsoft Agent Framework. A home for first-party
Python tools that plug into any chat client's shell / function surface. The
first tool is `LocalShellTool`.

## Installation

```bash
pip install agent-framework-tools --pre
```

## `LocalShellTool` quick start

```python
import asyncio
from agent_framework import Agent
from agent_framework.openai import OpenAIChatClient
from agent_framework.tools import LocalShellTool


async def main() -> None:
    client = OpenAIChatClient(model="gpt-5.4-nano")
    async with LocalShellTool() as shell:
        agent = Agent(
            client=client,
            instructions="You are a helpful assistant that can run shell commands.",
            tools=[client.get_shell_tool(func=shell.as_function())],
        )
        result = await agent.run("Print the current working directory.")
        print(result.text)


asyncio.run(main())
```

### Modes

- **Persistent** (default): a single long-lived shell session. `cd`, `export`,
  and shell functions persist across tool invocations.
- **Stateless** (`mode="stateless"`): each command runs in a fresh subprocess.

### Safety

> **`LocalShellTool` is not a sandbox.** It runs commands directly on the
> host with the agent process's permissions. Human approval provides a check
> before agent-requested commands run, but does not isolate the shell.
> Production use needs separately enforced isolation and restricted permissions.
> For untrusted input use a sandboxed executor, such as `DockerShellTool` for
> shell commands — see also
> [`agent-framework-hyperlight`](#relationship-to-agent-framework-hyperlight).

Defenses (in priority order):

- **Approval-in-the-loop** — when an agent calls the tool returned by
  `as_function()` with `approval_mode="always_require"` (the default),
  commands require approval through a `user_input_request` before they run.
  Disabling this requires `acknowledge_unsafe=True`. Direct calls to
  `run()` do not request approval, regardless of the configured approval mode.
- **Process-tree termination on timeout** via `psutil`, so child
  processes (`make`, watchers, network tools) cannot survive the timeout. On
  Windows, persistent PowerShell timeouts and output-limit overflows terminate
  the process tree directly instead of sending `CTRL+BREAK`, which enters the
  PowerShell debugger. Output captured before termination is retained. The
  persistent session is closed, and the next command starts a fresh shell;
  shell-local variables and working-directory changes from that session are lost.
- **Bounded output capture** with independent `max_stdout_bytes` and
  `max_stderr_bytes` settings, each defaulting to 64 KiB and requiring a positive
  value. Beginning and end portions are retained while excess bytes
  are discarded as the streams are read. Capture uses additional bounded
  read/decoding buffers; truncation notices and UTF-8 replacement can make the
  returned text larger than the data allowance. This is not a whole-process
  memory limit. Container memory limits do not cover the agent's host-side
  output buffers; enforce host resource limits separately.
- **Audit hook** (`on_command=…`) for SIEM / append-only logs.
- **Structured logging** through the standard `agent_framework.tools.shell`
  logger. See [Structured logging](#structured-logging).
- **Optional command-pattern filter** via `ShellPolicy(denylist=[...],
  allowlist=[...])`. **Empty by default.** This is a UX pre-filter, not a
  security boundary — operators are expected to supply patterns that
  match their workload (and they can be defeated by trivial obfuscation
  such as `\rm -rf /`, `${RM:=rm} -rf /`, `python -c "…"`, encoded
  payloads, or PowerShell-native equivalents). Isolation must be enforced
  separately, for example by the sandbox tier (`DockerShellTool`);
  neither approval nor command filters isolate the shell. See
  `tests/test_security.py` for the documented residual risk surface.

`workdir` and the per-call working-directory reset are **not** defenses.
`workdir` is only where commands start. By default, each persistent-mode
command is moved back to `workdir` before it runs, so a `cd` in one call does
not carry over to the next; pass `disable_workdir_reset_on_each_call=True` to
turn this off. The reset only happens when `workdir` is set explicitly.
Neither restricts file access: a
command can still change directory or use absolute paths to read and write
anywhere the agent process can.

Command-text filtering with `ShellPolicy` and required human approval:

> [!WARNING]
> The filters below can allow embedded commands, including `$(...)` and
> backticks, and do not enforce read-only access. Review the full command before
> approving it. Approval does not isolate the shell: commands still run with
> the application's permissions.

```python
from agent_framework.tools import LocalShellTool, ShellPolicy

shell = LocalShellTool(
    policy=ShellPolicy(allowlist=[r"^ls\b", r"^cat\b", r"^git status$"]),
    approval_mode="always_require",
)
```

Expose this tool to the agent through `shell.as_function()` and handle its
approval requests with human review. Calling `shell.run()` directly does not
request approval.

### Output limits

Both `LocalShellTool` and `DockerShellTool` accept separate limits for normal
output (`stdout`) and error output (`stderr`):

```python
from agent_framework.tools import DockerShellTool, LocalShellTool

local_shell = LocalShellTool(max_stdout_bytes=16 * 1024, max_stderr_bytes=4 * 1024)
docker_shell = DockerShellTool(
    docker_binary="/usr/bin/docker", max_stdout_bytes=16 * 1024, max_stderr_bytes=4 * 1024
)
```

These settings limit retained output, not how much a command may produce.
Persistent sessions keep the existing normal-output interruption threshold of
four times `max_stdout_bytes`. Changing `max_stderr_bytes` does not change that
threshold or introduce an error-output interruption rule. Stateless commands
are not stopped solely because either output allowance is exceeded.

### Structured logging

`LocalShellTool.run()` emits records at `INFO` level through the standard
`agent_framework.tools.shell` logger. The fields are set with `extra`, so they
are attributes on each `logging.LogRecord`:

- `shell.policy` — every command: `policy_decision` (`"allow"` or `"deny"`)
  and `denial_reason` (`"policy_denied"` or `None`).
- `shell.execution` — every allowed command: `outcome` (`"success"`,
  `"failure"`, `"timeout"`, `"exception"`, or `"cancelled"`), `exit_code`,
  `timed_out`, `duration_ms`, `error_type`, and `workdir`.

`workdir` is the directory where the command started. For persistent shells,
the tool checks the shell's current directory or verifies the per-call reset
target before running the command, and only when the logger is enabled for
`INFO`. If the directory cannot be verified, `workdir` is `None`.

These records do not include command text, output, or detailed policy reasons.
Exceptions and cancellation are logged and then re-raised unchanged.

```python
import logging


class ShellRecordHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == "shell.execution":
            print(record.outcome, record.exit_code, record.workdir)


shell_logger = logging.getLogger("agent_framework.tools.shell")
shell_logger.setLevel(logging.INFO)
shell_logger.addHandler(ShellRecordHandler())
```

### Cross-OS

- **Windows**: `pwsh -NoProfile -Command -` (falls back to `powershell.exe`).
- **Linux / macOS**: `/bin/bash --noprofile --norc` (falls back to `/bin/sh`).
- Override via the `shell=` constructor argument or the
  `AGENT_FRAMEWORK_SHELL` environment variable.
- **Full paths required**: `shell=`, `AGENT_FRAMEWORK_SHELL`, and the
  `docker_binary` of `DockerShellTool` must be full paths, such as
  `/usr/bin/zsh` or `C:\Program Files\PowerShell\7\pwsh.exe`. On Windows the
  path must also include the file extension. Short names (`zsh`) and relative
  paths (`bin/zsh`, `.\pwsh.exe`) are rejected, because they could pick up a
  file in the current directory. On Windows, wrap a path that contains spaces
  in double quotes when passing it as a string, for example
  `"C:\Program Files\PowerShell\7\pwsh.exe" -NoLogo`, or pass `shell=` as a
  list.
- **Default shell lookup**: the Windows default (`pwsh.exe`, then
  `powershell.exe`) is looked up only in the fully qualified entries of
  `PATH`. The current directory and relative `PATH` entries are never
  searched.
- **Shell `PATH`**: before the shell starts, empty and relative entries (such
  as `.` or `bin`) are removed from its `PATH`, so commands it runs are never
  looked up in the current directory. On Windows,
  `NoDefaultCurrentDirectoryInExePath=1` is also set, so `cmd.exe` runs a
  program from the working directory only when the command gives its relative
  path (for example `.\tool`). On Linux and macOS, `LocalShellTool` raises
  `ValueError` if no full directory path is left in `PATH` (for example
  `clean_env=True` without a `PATH` in `env`), because an empty or missing
  `PATH` would search the current directory. This can't be turned off.
- A path, like a `PATH` match, shows only that the file exists, not that it can
  be trusted, so keep `PATH` and the directories on it protected.

## `ShellEnvironmentProvider` — context provider

A model talking to a PowerShell session will sometimes default to bash
syntax (`export FOO=bar`, `ls -la`, `> /dev/null`) and vice versa.
`ShellEnvironmentProvider` is an `AIContextProvider` that probes the live
shell once per session — family, version, OS, working directory, and a
configurable list of CLI tools (`git`, `node`, `python`, `docker` by
default) — and injects a system-prompt block describing the shell idiom
to use and the available CLIs.

```python
from agent_framework.tools import (
    LocalShellTool,
    ShellEnvironmentProvider,
    ShellEnvironmentProviderOptions,
)

shell = LocalShellTool()
provider = ShellEnvironmentProvider(
    shell,
    ShellEnvironmentProviderOptions(probe_tools=("git", "uv", "node")),
)
agent = Agent(
    client=client,
    tools=[client.get_shell_tool(func=shell.as_function())],
    context_providers=[provider],
)
```

Probe failures from expected error types (timeouts, policy rejections,
spawn failures) are recorded as `None` fields in the snapshot rather
than raised; a missing CLI never fails the agent. A failed first probe
does not poison the cache — the next call retries.

## `DockerShellTool` — sandboxed tier

When commands originate from untrusted input (e.g. the model is acting on
prompt-injected document content), prefer `DockerShellTool`. With the
default isolation flags and a trusted container runtime, the container
is the intended security boundary and approval gating becomes optional.

```python
import asyncio
from agent_framework.tools import DockerShellTool


async def main() -> None:
    async with DockerShellTool(
        docker_binary="/usr/bin/docker",  # full path to the container runtime
        image="mcr.microsoft.com/azurelinux/base/core:3.0",
        approval_mode="never_require",  # container is the boundary
    ) as shell:
        result = await shell.run("uname -a && id")
        print(result.stdout)


asyncio.run(main())
```

Defaults applied to every container:

- `--network none` — no host or external network.
- `--user 65534:65534` — runs as `nobody:nogroup`.
- `--read-only` root filesystem; only mounted host paths are writable.
- `--cap-drop ALL` and `--security-opt no-new-privileges`.
- `--memory 512m`, `--pids-limit 256`, ephemeral `tmpfs /tmp`.

To expose a host directory, pass `host_workdir="/path"` (mounted
read-only by default; `mount_readonly=False` to allow writes).
`docker_binary` is required and must be the full path to the container
runtime (for example `docker_binary="/usr/bin/podman"` to use Podman). On
Windows include the extension, for example
`C:\Program Files\Docker\Docker\resources\bin\docker.exe`.

Applications that must pass additional Docker options can use
`unsafe_extra_run_args`. These trusted setup options are appended verbatim
and must come only from developer-controlled configuration. Never use values
from users, model output, or other untrusted sources. These options can weaken
or completely remove isolation. Review every option carefully. In particular,
avoid `--privileged`, `--network=host`, host-path volume mounts, and added
capabilities unless the application explicitly requires and secures them.

Arbitrary Docker configuration is trusted application setup. The
model-facing function accepts only a shell command and cannot choose Docker
options, but the restrictive profile is effective only when the complete
application configuration preserves it.

## Sandbox tiers at a glance

| Use case | Tool | Sandbox |
|---|---|---|
| Run *code* (untrusted) | `HyperlightCodeActProvider.execute_code` (`agent-framework-hyperlight`) | Hyperlight WASM microVM |
| Run *shell* (untrusted) | `DockerShellTool` | OCI container (network-off, non-root, capabilities dropped) |
| Run *shell* (trusted dev) | `LocalShellTool` | None; human approval for agent calls by default |

## Relationship to `agent-framework-hyperlight`

`agent-framework-hyperlight` is a **code** sandbox (a single WASM guest
loaded into a microVM, called via a hostcall ABI — there is no kernel,
userland, or shell binary inside). It is the right tier for executing
generated *code*. For sandboxing *shell* commands, the realistic tier is
OCI, which `DockerShellTool` provides.
