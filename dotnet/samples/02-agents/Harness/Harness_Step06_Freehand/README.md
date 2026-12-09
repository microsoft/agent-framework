# Harness Step 06: Freehand-Inspired Minimal Harness

This sample demonstrates how to compose the minimal harness architecture from
[Freehand: The Bitter Lesson Comes to Agent Harnesses](https://arxiv.org/abs/2612.02442)
([FreeHand project](https://microsoft.github.io/FreeHand/)) using existing Microsoft Agent Framework
.NET building blocks without using `HarnessAgent`.

## How Freehand Maps to Agent Framework (.NET)

Freehand returns strategy, execution, and working-memory decisions to the model by exposing three
levers while keeping safety boundaries on the host:

| Freehand lever | .NET Agent Framework implementation in this sample |
| --- | --- |
| Descriptive runtime prompt (~200 words, no workflow rules) | `BuildFreehandPrompt()` in `Program.cs` passed via `ChatOptions.Instructions` |
| Single self-timed `bash(command, timeout_s)` tool | `DockerShellExecutor` (`Microsoft.Agents.AI.Tools.Shell`) running `mcr.microsoft.com/dotnet/sdk:11.0` with GNU `timeout` inside the container, rolling head/tail stream capping, and persisted `PWD` and exported variables |
| Model-editable conversation history | `FileChatHistoryProvider` (`transcript.jsonl` in `/workspace`), reloaded before every model call via `RequirePerServiceCallChatHistoryPersistence = true` and `AsIChatClientWithStoredOutputDisabled` (`StoredOutputEnabled = false` plus `ReasoningEncryptedContent`) |
| Per-turn resource meter and hard limits | `UsageMeterChatClient` (`DelegatingChatClient` middleware registered via `.AsBuilder().UseUsageMeter(meter)`) inner to `PerServiceCallChatHistoryPersistingChatClient` so budget and context checks inspect the reconstructed and model-edited history before model dispatch |

### Differences from the Paper

- **Transcript format**: `transcript.jsonl` uses Agent Framework's `ChatMessage` JSON Lines format (`AgentAbstractionsJsonUtilities.DefaultOptions`, UTF-8 without BOM) instead of provider-specific wire arrays. Invalid JSON edits, deleted files, symlink substitutions, or edits that break tool-call/result pairing are automatically reverted to the last valid snapshot with a diagnostic note.
- **Context size measurement**: The meter reports the previous call's actual input token count and checks a character-based estimate before the next call.
- **Default command timeout**: Commands default to 600 seconds (overridable per call via `timeout_s` up to 3,600 seconds), whereas the paper's shell has no default timeout. Because `DockerShellExecutor.RunAsync` currently uses a construction-time timeout, this sample enforces per-call timeouts with GNU `timeout` inside the container without modifying framework packages.
- **Native .NET 11 task and cross-platform Docker**: The demo task (`LedgerScenario.cs`, synthetic 150,000-row buggy expense ledger) builds and runs offline (`--network none`) inside `mcr.microsoft.com/dotnet/sdk:11.0`, and runs on Windows (Docker Desktop), Linux, and macOS.

## Prerequisites

- [.NET 11 SDK](https://dotnet.microsoft.com/download) (required by `dotnet/global.json` when building inside this repository) and the .NET 10 runtime (needed by this sample's `net10.0` host).
- Docker Desktop or Docker Engine capable of running Linux containers (`mcr.microsoft.com/dotnet/sdk:11.0` is pulled automatically if not cached).
- A Microsoft Foundry project endpoint and Azure CLI login (`az login`).

```powershell
$env:FOUNDRY_PROJECT_ENDPOINT = "https://your-account.services.ai.azure.com/api/projects/your-project"
$env:FOUNDRY_MODEL = "gpt-5.4-mini"
```

## Running the Sample

```powershell
cd dotnet/samples/02-agents/Harness/Harness_Step06_Freehand
dotnet run --tl:off
```

The sample creates a temporary workspace containing the synthetic buggy `.NET 11` expense ledger
project and 150,000-row CSV export (`LedgerScenario.cs`), starts an offline Linux container, runs
the Freehand `ChatClientAgent`, and prints the final answer, usage meter summary, transcript edit
count, and path to `transcript.jsonl`.

Update `ModelPricing.Default` in `UsageMeterChatClient.cs` to match your provider, deployment tier,
and pricing contract.

## Observed Test Results in Microsoft Agent Framework

During development of this sample, we ran a small 40-trial evaluation comparing three MAF setups
(`DefaultHarness`, `LeanHarness`, and `Freehand`) across four native C# (.NET 11) tasks (expense
ledger repair, a 38-second timeout optimizer, multi-log SLA triage, and a compliance audit) on
Foundry deployments (`gpt-5.4-mini-1`, `gpt-5.6-sol`, and `gpt-6-luna`).

> **Important caveat:** Performance, token usage, and cost vary widely across models, prompt shapes,
> pricing tiers, and application domains. Do **not** pick a harness solely from this snapshot. Treat
> these observations as a starting hypothesis and run evaluations on your own tasks and models.

| Model | MAF configuration | Pass Rate | Turn-1 Prefix | Prompt Cache Hit | Avg Turns | Avg Cost (illustrative list rates) | Compactions | Transcript Edits |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `gpt-5.4-mini-1` | `DefaultHarness` (`AsHarnessAgent`) | 3/4 (75%) | 3,746 | 71.8% | 12.0 | $0.0607 | 6 | 0 |
| `gpt-5.4-mini-1` | `LeanHarness` (32K compaction window) | 1/4 (25%) | 225 | 66.1% | 9.8 | $0.0540 | 15 | 0 |
| `gpt-5.4-mini-1` | `Freehand` (`ChatClientAgent`) | 3/4 (75%) | 487 | 80.7% | 9.2 | $0.0349 | 0 | 0 |
| `gpt-5.6-sol` | `DefaultHarness` (`AsHarnessAgent`) | 3/4 (75%) | 3,746 | 90.2% | 36.2 | $0.3194 | 112 | 0 |
| `gpt-5.6-sol` | `LeanHarness` (32K compaction window) | 4/4 (100%) | 225 | 31.4% | 7.8 | $0.2246 | 12 | 0 |
| `gpt-5.6-sol` | `Freehand` (`ChatClientAgent`) | 4/4 (100%) | 487 | 73.4% | 7.5 | $0.1012 | 0 | 0 |
| `gpt-6-luna` | `DefaultHarness` (`AsHarnessAgent`) | 4/4 (100%) | 3,746 | 61.0% | 11.2 | $0.9156 | 19 | 0 |
| `gpt-6-luna` | `LeanHarness` (32K compaction window) | 4/4 (100%) | 225 | 35.0% | 11.0 | $0.9976 | 21 | 0 |
| `gpt-6-luna` | `LeanHarness` (272K compaction window) | 4/4 (100%) | 225 | 86.3% | 10.2 | $0.4751 | 0 | 0 |
| `gpt-6-luna` | `Freehand` (`ChatClientAgent`) | 4/4 (100%) | 488 | 84.9% | 10.5 | $0.3577 | 0 | 0 |

### Key Practical Takeaways for Agent Framework

1. **Turning off unneeded providers on `HarnessAgent` captures most of the savings**: Sizing
   `MaxContextWindowTokens` to the model's real window (`272K`) and disabling unused providers on
   `HarnessAgent` (`LeanHarness`) brought `gpt-6-luna` cost down from `$0.9156` to `$0.4751` with
   100% pass rate and 86.3% cache hits, without making chat history model-editable.
2. **Avoid overly tight compaction thresholds**: With a 32K input budget, `ContextWindowCompactionStrategy`
   evicts tool outputs at 50% (16K) on nearly every subsequent turn, invalidating prompt caches
   (dropping `gpt-6-luna` cache hits from 86.3% to 35.0% and doubling cost).
3. **Avoid mixing `FileAccessProvider` with a shell unless needed**: On the audit task, `gpt-5.6-sol`
   made 149 `file_access_read` calls and 0 `run_shell` calls when both were mounted, failing the task.
4. **Short fixed shell timeouts can cause retry loops**: `DockerShellExecutor.DefaultTimeout` (30s)
   repeatedly cut off a 38-second test suite until raised or controlled per command.
5. **Model-editable history rarely triggers on short tasks**: Across all 12 `Freehand` trials (6 to 15
   turns), models made 0 edits to `transcript.jsonl`. Editable history mainly helps on much longer
   trajectories.

## Security Notes

- This sample is educational and is not a production sandbox.
- The Docker container uses `--network none`, `--read-only`, `--cap-drop ALL`,
  `--security-opt no-new-privileges`, memory/PID/CPU limits, and a non-root user.
- The host workspace directory is mounted writable so the agent can edit code and `transcript.jsonl`.
  Treat everything inside the workspace after a run as untrusted model-written code; inspect it
  without executing it directly on your host machine.
- Allowing a model to edit its own persisted transcript (`transcript.jsonl`) removes the host's
  immutability guarantee over prior conversation turns and should only be used inside isolated
  single-user sandboxes.
- If the process is terminated abruptly, a container may remain behind. Inspect with
  `docker ps --filter name=af-shell-` and remove with `docker rm -f <id>`.
