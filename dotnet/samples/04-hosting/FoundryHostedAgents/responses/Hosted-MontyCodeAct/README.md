# Contoso retail analysis with Monty CodeAct

This .NET Responses agent exposes one `execute_code` tool. In a single program, the model
can query two regions and two warehouses concurrently, read quarterly targets from
`/workspace/quarterly_targets.json`, and write a report. The
[Monty provider](../../../../../src/Microsoft.Agents.AI.Monty/README.md) runs the program
in a native Rust worker and routes file operations through `monty-fs`. No Python installation
is required.

## Run locally

Use Linux (glibc 2.28+), WSL or macOS on x64 or Arm64. Install the repository's .NET SDK,
the ASP.NET Core 10 runtime, Rust 1.98+ with Cargo, Bash, curl and unzip. Sign in with
`az login`. You need access to a Microsoft Foundry project and a model that supports tools.

From this directory in the repository, set the **process environment** and build:

```bash
export FOUNDRY_PROJECT_ENDPOINT=https://your-account.services.ai.azure.com/api/projects/your-project
export FOUNDRY_MODEL=gpt-5.4-nano
export ASPNETCORE_URLS=http://localhost:8088
dotnet build -c Release
bash ../../../../../src/Microsoft.Agents.AI.Monty/native/install.sh bin/Release/net10.0/native
dotnet run -c Release --no-build --no-launch-profile
```

The app does not load `.env` files. If `FOUNDRY_MODEL` is blank, it uses
`AZURE_AI_MODEL_DEPLOYMENT_NAME`, then `gpt-5.4-nano`. Both executables are discovered
beside the app. The installer verifies the Monty 1.7.0 archive and builds the bridge.

In a second terminal in this directory, use the Azure Developer CLI (`azd`) with its AI
extension, or send the same prompt with a Responses client:

```bash
azd ai agent invoke --local "Compare North and West sales with quarterly targets. Calculate revenue, gross profit and variance in dollars. Identify low-stock products for Seattle and Portland and save the analysis as a JSON report."
```

With the supplied data, North is $700 above target and West is $725 below. Look for
`Microsoft.Agents.AI.Monty` in the server logs. Information events include the worker,
bridge and captured file counts. Debug events also show the four host calls.

## Workspace and trust

The guest sees `/workspace`. Locally this maps to `$HOME/.hosted-monty-codeact`. In the
hosted container it maps to `/home/session/workspace` on Foundry's per-session disk.
The sample seeds the targets file only if its path is unused. If a previous session left
a directory or link there, startup leaves it intact. Restore a regular targets file before analysis.

**Generated code can read, overwrite, rename or delete every file under this directory.**
`ReadWrite` changes persist even if the program fails. The 1 MiB write budget is per
execution, not a storage quota. Never mount `$HOME`, credentials, application files or
`$HOME/.checkpoints`. Keep the local server on loopback: all local callers share one
workspace and the sample does not authenticate them.

> [!WARNING]
> Cancelling a request or reaching the timeout can stop Monty but cannot forcibly stop
> .NET host tools. If you add a tool that writes reports, make it honor cancellation.
> Otherwise, it could overwrite a report after the next request starts in the same session.
> Use separate Foundry sessions for unrelated callers. If you override the workspace path,
> give each session its own writable directory.

Only a trusted operator should set `MONTY_WORKSPACE_HOST_PATH`. Use an absolute, private
directory accessible to the app, never a path supplied by a user or model. The sample
rejects symbolic links anywhere in this path and overlap with checkpoints or the app. An override
outside the session home does not inherit Foundry's session persistence or isolation.
Use `ReadOnly` for inputs or `Overlay` for disposable edits.

After successful execution, `captureWrites` returns eligible changed files as `DataContent`
in the **tool result**. The assistant's final message need not include an attachment.
Capture is separate from persistence: an overlay can return a file without saving it, and
a file too large to capture can still be on disk.

## Build for Foundry

The repository build uses project references. The container restores NuGet packages.
Until `Microsoft.Agents.AI.Monty` is published, prepare a **disposable copy** outside the
repository. The helper rewrites its project version and replaces its `local-feed` folder:

```bash
sample="$(mktemp -d)"
cp .dockerignore azure.yaml Dockerfile HostedMontyCodeAct.csproj Program.cs session-entrypoint.sh "$sample/"
../../scripts/add-local-framework-feed.sh "$sample"
cd "$sample"
```

Use that folder for the [Foundry hosted agent](https://learn.microsoft.com/azure/ai-foundry/agents/concepts/hosted-agents)
deployment. Configure the project and `AZURE_AI_MODEL_DEPLOYMENT_NAME` in the azd
environment before provisioning and deploying. The Dockerfile runs the installer from the
restored package. The final image contains neither Python nor the Rust toolchain. Native
notices and the runtime inventory are in `/app/native/licenses`.

Foundry can mount a root-owned home at startup. The entrypoint changes ownership only on
`/home/session` and an existing non-link `workspace`, never recursively or on a custom
path. It drops privileges to `app` before starting .NET or either native process.

After a deployed invocation with the default workspace, use the same hosted session to
retrieve the report. The file API resolves paths relative to the session home. By default,
azd uses the last invocation's session; use `--session-id` to select another existing session.

```bash
azd ai agent files stat /workspace/retail-operations-report.json
azd ai agent files download /workspace/retail-operations-report.json --target-path ./report.json
```
