# Microsoft.Agents.AI.Monty

`MontyCodeActProvider` gives an agent one `execute_code` tool. The model writes a program
that can call .NET functions and work with files you explicitly provide. The program runs
in a fresh [Monty](https://github.com/pydantic/monty/tree/v1.7.0) Rust worker, not in the
agent process. Monty implements a subset of Python. It does not require CPython, pip, or
the Python Agent Framework.

## Install the native assets

The preview NuGet package targets .NET 10 and 11. It contains an installer and the Rust
filesystem bridge source, not native binaries. Provision the assets **at build time** on
the target platform (Linux with glibc 2.28+ or macOS, x64 or Arm64). The provider never
downloads or builds code at runtime.

Set `GeneratePathProperty="true"` on the `Microsoft.Agents.AI.Monty` package reference.
From the application project directory, after restoring the package:

```bash
dotnet publish -c Release -o ./publish
package="$(dotnet msbuild -nologo -getProperty:PkgMicrosoft_Agents_AI_Monty)"
bash "$package/native/install.sh" ./publish/native
```

For tools without file mounts, append `--worker-only` to skip the bridge build. The installer
uses Bash, curl, unzip, and `sha256sum` or `shasum`. File mounts also require Cargo and Rust
1.98 or later **on the build machine**. The script treats the official runtime wheel as a ZIP,
verifies its pinned SHA-256, and extracts the native worker and its distribution metadata.
To use a mirrored copy, set `MONTY_RUNTIME_WHEEL` to the matching local archive. The same
digest check applies. Keep `native/licenses` with the deployment.

For local development, run the installer against the `native` subdirectory of your build
output instead. From a source checkout the same script is at
`dotnet/src/Microsoft.Agents.AI.Monty/native/install.sh`.

## Use the provider

This example uses `ChatClientAgent` from `Microsoft.Agents.AI` and an existing `IChatClient`.

```csharp
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.Monty;
using Microsoft.Extensions.AI;

using var codeAct = new MontyCodeActProvider(new()
{
    Tools = [AIFunctionFactory.Create((int units) => units * 25, name: "revenue")],
    FileMounts =
    [
        MontyFileMount.CreateMemory("/work", writeBytesLimit: 64 * 1024),
    ],
});

// chatClient is your configured IChatClient.
var agent = new ChatClientAgent(chatClient, new ChatClientAgentOptions
{
    AIContextProviders = [codeAct],
});
```

For example, the model can pass this source to `execute_code`:

```python
from pathlib import Path
amounts = await asyncio.gather(revenue(units=3), revenue(units=7))
Path("total.txt").write_text(str(sum(amounts)))
sum(amounts)
```

Only provider-owned tools are visible to the guest. Use keyword arguments and `await`.
Use `await call_tool("tool-name", value=1)` for a name that is not a usable Python identifier
or is reserved, including builtins such as `sum`.
`asyncio` is imported automatically. An unawaited tool coroutine does not start host work.
Type checking runs before execution by default. It uses signatures derived from tool schemas,
not a full JSON Schema validator. Set `TypeCheckingDisabled = true` to skip it.
The tool description includes complex parameter schemas in full.
Set `UseFullToolSchema` to select additional tools for full descriptions.

`MontyExecuteCodeFunction` is the standalone `AIFunction` alternative. Both surfaces return
`TextContent` for printed output, stderr and the JSON final value, plus `DataContent` for
captured files. Each file's virtual path is in `AdditionalProperties["path"]`. The example
returns `250` and a `total.txt` attachment. Unreadable files and files over capture limits
produce one omission notice. Files that disappeared before capture are skipped.

## Files and persistence

With no mounts the guest has no filesystem. A separate Rust process handles mounted file
operations through `monty-fs`. The first effective mount is the working directory. Nested
virtual paths use the most specific mount. Use disjoint, dedicated host directories.
On macOS, do not nest mounts under a host-backed mount: the provider rejects these
configurations because the volume may resolve case aliases. Memory parents allow nesting.
Capture returns one attachment per device/inode for direct host writes on Unix.

- `MontyFileMount.CreateMemory` creates a fresh private overlay with optional `MontyFile`
  inputs. It captures changes by default. File contents stay in memory.
- `new MontyFileMount(hostPath, "/data")` gives read-only access to an existing directory.
- `MontyFileMountMode.Overlay` allows edits without changing the host directory.
- `MontyFileMountMode.ReadWrite` persists edits immediately, **even if execution later fails**.
  Pass `captureWrites: true` to return changed files from a writable host or overlay mount.

`WorkspaceRoot` exposes an existing directory read-write at `/input` with capture enabled. An explicit
`/input` mount takes precedence. `GetFileMounts` lists explicit registrations only.
Host-directory mounts are disabled on native Windows. Use Linux or WSL for these mounts.

The provider snapshots tools and mounts for each run. Duplicate names and virtual paths
replace earlier registrations. Executions with direct writable mounts take turns on the
same provider or standalone function. Sequential nested calls share their caller's turn.
Concurrent nested writes or overlapping access from the parent are rejected. Independent
providers and other processes do **not** coordinate. Captures track successful guest
operations, not a scan of changes made by other processes.

> [!WARNING]
> Cancellation and timeouts can stop the native Monty worker but cannot forcibly stop
> .NET host tools. The provider can release the workspace while a tool is still running.
> If the tool ignores cancellation, it can modify files during the next execution, even
> on the same provider. Make host tools honor cancellation. Give unrelated callers
> separate writable workspaces.

## Approval, limits and trust

Approval is bundled around `execute_code`. `AlwaysRequire` always requires approval;
`NeverRequire` still requires approval when any registered tool exposes `ApprovalRequiredAIFunction`
through `GetService`. Individual calls inside one approved program do not prompt again.
If `execute_code` did not require approval, Monty rechecks the same tools before starting
the program and before each host tool call. If any tool now requires approval, execution
stops. Start a new agent run or recreate the standalone function to refresh the approval policy.
Keep sensitive side-effecting operations as direct tools when they require per-call approval.

Approval is enforced by an approval-aware agent loop, not by calling `InvokeAsync` directly.
Mounts do not request approval. Never mount secrets, application files, or configuration.
Treat guest output as untrusted. Host tools run with the agent's authority: authorize each
operation, validate inputs, and honor cancellation. Cancellation does not undo side effects.

Defaults include a 30-second parent timeout, a 30-second feed and 5-second turn, 64 MiB of
guest memory, 128 suspensions, 16 pending calls, and a 2 MiB frame. The parent timeout
includes waiting for workspace access. Setting `MaxSuspensions` to `null` selects 1,000;
setting `MaxTotalSleepDuration` to zero disables positive sleeps. The frame limit includes
the prelude, and applies separately to the filesystem configuration with Base64-encoded seeds.
Capture is limited to
20 files, 512 KiB per file and 1 MiB total. Capture limits are **not** write quotas.
Configure `writeBytesLimit` on each writable mount and enforce host-level storage limits.
The interpreter's limits do not bound total process memory or host tool execution.

Tool invocation exceptions become catchable guest errors. Invalid host results instead stop
execution, including results over `MaxToolResultBytes` (1 MiB by default), 20,000 arena nodes,
64 levels of nesting, nonfinite numbers and integer magnitudes over 1,800 bytes. These
checks cannot limit memory used inside a tool or its own serializer. Guest dictionaries
with keys that produce the same JSON property name are rejected rather than losing data.

The managed client speaks protocol 9 to `monty subprocess` (Monty 1.7.0). Protect the
native binaries and their directories from writes by untrusted users. Resolution order:
explicit absolute `MontyExecutablePath` / `FileSystemBridgeExecutablePath`, absolute
`MONTY_EXECUTABLE_PATH` / `MONTY_FS_BRIDGE_PATH`, then `native/`, the application directory,
and `runtimes/<rid>/native/` under it. The provider never searches `PATH`. It clears the
child environment except for required Windows variables and trusted `WorkerEnvironment` entries.
Process separation isolates crashes; it does not replace OS-level isolation.

For structured logs, pass an `ILoggerFactory` to either constructor, for example
`new MontyCodeActProvider(options, loggerFactory: loggerFactory)`. The log category and
activity source are both `Microsoft.Agents.AI.Monty`. Information events cover execution,
worker startup, and capture counts. Debug adds tool calls. The provider does not log source,
arguments, results, file contents or host paths. `IncludeDetailedErrors` defaults to `false`.
Enable it only for trusted debugging: the guest can catch and print host error details.
It does not enable payload logging.
