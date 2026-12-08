# Harness Step 06: Freehand-Inspired Minimal Harness and MAF Benchmark

This sample demonstrates how to compose the minimal harness architecture from
[Freehand: The Bitter Lesson Comes to Agent Harnesses](https://arxiv.org/abs/2612.02442)
([FreeHand project](https://microsoft.github.io/FreeHand/)) using existing Microsoft Agent Framework
.NET building blocks, and includes a built-in `--benchmark` runner that evaluates it head-to-head
against `HarnessAgent` (`Microsoft.Agents.AI.Harness`) on native C# (.NET 11) tasks.

## How Freehand Maps to Agent Framework (.NET)

Freehand returns strategy, execution, and working-memory decisions to the model by exposing three
levers while keeping safety boundaries on the host:

| Freehand lever | .NET Agent Framework implementation in this sample |
| --- | --- |
| Descriptive runtime prompt (~200 words, no workflow rules) | `FreehandAgentFactory.BuildFreehandPrompt()` passed via `ChatOptions.Instructions` |
| Single self-timed `bash(command, timeout_s)` tool | `DockerShellExecutor` (`Microsoft.Agents.AI.Tools.Shell`) running `mcr.microsoft.com/dotnet/sdk:11.0` with GNU `timeout` inside the container and persisted `PWD` / exported variables |
| Model-editable conversation history | `FileChatHistoryProvider` (`transcript.jsonl` in `/workspace`), reloaded before every model call via `PerServiceCallChatHistoryPersistingChatClient` and `AsIChatClientWithStoredOutputDisabled` (`StoredOutputEnabled = false` + `ReasoningEncryptedContent`) |
| Per-turn resource meter and hard limits | `UsageMeterChatClient` placed inner to `PerServiceCallChatHistoryPersistingChatClient` so budget and context checks inspect the full reconstructed (and model-edited) history before model dispatch |

### Differences from the Paper and Python PR #10631

- **Native C# (.NET 11) sandbox tasks**: Every scenario builds and runs offline (`--network none`) inside `mcr.microsoft.com/dotnet/sdk:11.0` with no NuGet restore required.
- **Cross-platform Docker support**: Runs natively on Windows (Docker Desktop with `ContainerUser.Default`), Linux, and macOS (host UID/GID).
- **Per-call timeouts without framework edits**: `DockerShellExecutor.RunAsync` currently uses a construction-time timeout (`DockerShellExecutorOptions.Timeout`). This sample keeps all changes sample-only by wrapping commands with GNU `timeout --signal=INT --kill-after=5` inside the container while saving `PWD` and exported variables across calls.
- **Transcript serialization and safety**: `transcript.jsonl` uses `ChatMessage` JSON via `AgentAbstractionsJsonUtilities.DefaultOptions` (UTF-8 without BOM). Invalid JSON edits or edits that drop an unresolved pending tool call are automatically reverted to the last valid snapshot with a diagnostic note, matching Appendix B of the paper.

## Prerequisites

- [.NET 10 SDK](https://dotnet.microsoft.com/download) (or newer) to build and run the host sample.
- Docker Desktop or Docker Engine capable of running Linux containers (`mcr.microsoft.com/dotnet/sdk:11.0` is pulled automatically if not cached).
- A Microsoft Foundry project endpoint and Azure CLI login (`az login`).

```powershell
$env:FOUNDRY_PROJECT_ENDPOINT = "https://your-account.services.ai.azure.com/api/projects/your-project"
$env:FOUNDRY_MODEL = "gpt-5.4-mini"
```

## Running the Sample

### 1. Run the single Freehand demo (`ledger-repair`)

```powershell
cd dotnet/samples/02-agents/Harness/Harness_Step06_Freehand
dotnet run --tl:off
```

This creates a temporary workspace containing a synthetic buggy .NET 11 expense ledger with a
150,000-row CSV export, runs the Freehand agent inside an offline Docker container, prints the
per-turn meter and transcript edit count, and verifies the resulting `Ledger/` code using an
independent external copy of the tests and data.

### 2. Offline scenario sanity check (no LLM calls)

```powershell
dotnet run --tl:off -- --verify-scenarios
```

Confirms that all four native C# (.NET 11) benchmark scenarios start in a failing state and pass
100% inside the Linux `.NET 11` container when their reference solutions are applied.

### 3. Run the head-to-head MAF benchmark

```powershell
dotnet run --tl:off -- --benchmark --models gpt-5.4-mini-1,gpt-5.6-sol,gpt-6-luna --rounds 1
```

Optional flags:

- `--models <csv>`: Foundry deployment names to test.
- `--arms <csv>`: Subset of `DefaultHarness`, `LeanHarness`, `Freehand`.
- `--tasks <csv>`: Subset of `ledger-repair`, `timeout-optimizer`, `noisy-triage`, `compliance-audit`.
- `--rounds <n>`: Number of rounds per combination (default `1`).
- `--context-window <tokens>`: Override the context limit (Freehand hard cap and `HarnessAgent` compaction input budget).
- `--effort <none|low|medium|high>`: Optional reasoning effort passed in `ChatOptions.Reasoning`.
- `--out <path>`: Output folder for `benchmark-results.json` and `benchmark-summary.md`.

## Verified MAF Benchmark Results

To ground whether Freehand's claims actually hold for Microsoft Agent Framework, we ran **40 live
externally verified trials** against Foundry (`gpt-5.4-mini-1`, `gpt-5.6-sol`, `gpt-6-luna`) across
four native C# (.NET 11) scenarios inside `mcr.microsoft.com/dotnet/sdk:11.0`:

1. **`ledger-repair`**: Native C# port of PR #10631 (150K-row messy CSV, 12 bugs, leftover verbose stderr logging, full JSON report diff).
2. **`timeout-optimizer`**: 3 bugs in a time-series calibrator plus a ~38-second cross-validation test that exceeds `DockerShellExecutor.DefaultTimeout` (30s).
3. **`noisy-triage`**: 5 large distributed service logs (~6 MB), 4 interacting parser/correlator/SLA bugs, and noisy failure dumps under a tight 32K token context cap.
4. **`compliance-audit`**: Control task with no pre-existing test suite: read `RULES.md` (6 access policies plus exception handling) and produce exact `reports/violations.json` and `reports/executive_summary.md` deliverables.

### Three MAF Arms Evaluated

- **`DefaultHarness`**: Real `HarnessAgent` (`AsHarnessAgent`) with `HarnessAgent.DefaultInstructions`, `TodoProvider`, `AgentModeProvider` (`DefaultMode = "execute"` so headless runs operate autonomously), `FileMemoryProvider`, `FileAccessProvider` (all tools auto-approved), `AgentSkillsProvider`, `DockerShellExecutor` with `DockerShellExecutor.DefaultTimeout` (30s), and `ContextWindowCompactionStrategy` (`InputBudgetTokens = 32,000`, tool eviction at 50% / 16K).
- **`LeanHarness`**: Same `HarnessAgent` class with optional providers disabled (`DisableTodoProvider`, `DisableAgentModeProvider`, `DisableFileMemory`, `DisableAgentSkillsProvider`, `FileAccessStore = null`), concise shell instructions, 600s `DockerShellExecutor`, and `ContextWindowCompactionStrategy`. On `gpt-6-luna` we ran a fourth control arm, **`LeanHarness (272K)`**, setting the compaction input budget to `272,000` tokens so compaction did not fire prematurely.
- **`Freehand`**: Minimal `ChatClientAgent` with the ~200-word descriptive runtime prompt, single self-timed `bash(command, timeout_s)` tool, editable `transcript.jsonl`, and `UsageMeterChatClient` (32K hard context limit, no auto-compaction).

### Aggregate Results (40 Externally Verified Trials)

Costs use consistent illustrative OpenAI list rates (`gpt-5.4-mini-1`: $0.75 / $0.075 / $4.50 per 1M uncached input / cached input / output; `gpt-5.6-sol`: $2.50 / $0.25 / $15.00; `gpt-6-luna`: $10.00 / $1.00 / $50.00). Note: the recorded `Avg Time` figures below include post-run container verification overhead (about 45s on `timeout-optimizer`, applied equally across arms); `BenchmarkRunner` now stops the agent timer before disposal and verification for future runs.

| Model | Arm | Pass Rate | Turn-1 Prefix | Avg Peak Ctx | Prompt Cache Hit | Avg Turns | Avg Tool Calls | Avg Cost | Avg Time | Compactions | Transcript Edits |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gpt-5.4-mini-1` | `DefaultHarness` | 3/4 (75%) | 3,746 | 22,773 | 71.8% | 12.0 | 14.5 | $0.0607 | 181.5s | 6 | 0 |
| `gpt-5.4-mini-1` | `LeanHarness` (32K) | 1/4 (25%) | 225 | 15,496 | 66.1% | 9.8 | 9.2 | $0.0540 | 134.4s | 15 | 0 |
| `gpt-5.4-mini-1` | `Freehand` | 3/4 (75%) | 487 | 16,662 | 80.7% | 9.2 | 9.0 | **$0.0349** | 135.7s | 0 | 0 |
| `gpt-5.6-sol` | `DefaultHarness` | 3/4 (75%) | 3,746 | 14,586 | 90.2% | 36.2 | 87.0 | $0.3194 | 372.2s | 112 | 0 |
| `gpt-5.6-sol` | `LeanHarness` (32K) | **4/4 (100%)** | 225 | 18,942 | 31.4% | 7.8 | 9.8 | $0.2246 | 129.3s | 12 | 0 |
| `gpt-5.6-sol` | `Freehand` | **4/4 (100%)** | 487 | 17,447 | 73.4% | **7.5** | **8.8** | **$0.1012** | **127.8s** | 0 | 0 |
| `gpt-6-luna` | `DefaultHarness` | **4/4 (100%)** | 3,746 | 19,591 | 61.0% | 11.2 | 15.0 | $0.9156 | 169.2s | 19 | 0 |
| `gpt-6-luna` | `LeanHarness` (32K) | **4/4 (100%)** | 225 | 15,679 | 35.0% | 11.0 | 10.2 | $0.9976 | 132.6s | 21 | 0 |
| `gpt-6-luna` | `LeanHarness` (272K) | **4/4 (100%)** | 225 | 17,952 | **86.3%** | 10.2 | **9.8** | $0.4751 | 172.5s | 0 | 0 |
| `gpt-6-luna` | `Freehand` | **4/4 (100%)** | 488 | **12,656** | 84.9% | 10.5 | 10.2 | **$0.3577** | **151.3s** | 0 | 0 |

### What Holds Up (and What Does Not) for Agent Framework

1. **Cost savings versus `DefaultHarness` are real (42% to 68% cheaper across all three models).**
   `DefaultHarness` carries a 3,746-token Turn-1 static prefix (versus 487 in `Freehand` and 225 in
   `LeanHarness`) and adds ritual calls (`todos_add`, `file_memory_ls`, `todos_complete`) on every
   task.
2. **Specialized-tool anchoring and short fixed timeouts are real failure modes in `HarnessAgent`.**
   - On `compliance-audit` with `gpt-5.6-sol`, mounting `FileAccessProvider` alongside `run_shell`
     anchored the model into making **149 `file_access_read` calls and 0 `run_shell` calls** across
     41 turns (34 compactions), ending in failure. Removing `FileAccessProvider` (`LeanHarness` and
     `Freehand`) let the exact same model pass in 9 to 11 shell calls.
   - On `timeout-optimizer` (38s test vs `DockerShellExecutor.DefaultTimeout` of 30s), `DefaultHarness`
     spent 14 turns / 20 tool calls / `$0.84` on `gpt-6-luna` (and 42 turns / 57 tool calls on
     `gpt-5.6-sol`), whereas `LeanHarness` (600s) and `Freehand` (self-timed) both passed in 5 to 7
     turns at `$0.14` to `$0.16`.
3. **MAF's `ContextWindowCompactionStrategy` can break prompt caching when configured tightly.**
   Because `ContextWindowCompactionStrategy` defaults to `DefaultToolEvictionThreshold = 0.5` (16K
   tokens on a 32K budget), crossing 16K caused compaction to fire on nearly every subsequent turn.
   Mutating earlier messages invalidated the provider's prompt cache, dropping `gpt-6-luna` cache
   hits on `LeanHarness` from **86.3% down to 35.0%** (and as low as **3.5%** on `gpt-5.6-sol`
   `ledger-repair`), more than doubling cost (`$0.9976` vs `$0.4751`). Always size
   `MaxContextWindowTokens` to the model's real window rather than an artificially small cap.
4. **Model-editable `transcript.jsonl` was never used on short-to-medium tasks (0 edits in 12/12 Freehand trials).**
   Even when `gpt-5.4-mini-1` watched its meter reach `31,928 of 32,000` tokens on `ledger-repair`,
   it never edited `transcript.jsonl` and hit the context cap. Comparing `LeanHarness (272K)`
   (`$0.4751`) against `Freehand` (`$0.3577`) on `gpt-6-luna` shows that simply turning off unneeded
   providers on `HarnessAgent` and avoiding premature compaction already captures most (~79%) of the
   cost reduction without giving the model write access to its own chat history.
5. **Lower-tier models (`gpt-5.4-mini-1`) still suffer if you strip guidance too aggressively without feedback.**
   `LeanHarness` dropped from 3/4 (`DefaultHarness`) to 1/4 on `gpt-5.4-mini-1`, whereas `Freehand`
   kept 3/4 at 42% lower cost.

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
