# Harness Agent Samples

Samples demonstrating the [Harness AIContextProviders](../../../src/Microsoft.Agents.AI/Harness/) — reusable providers that add planning, task management, and mode tracking to any `ChatClientAgent`.

## Samples

| Sample | Description |
| --- | --- |
| [Harness_Step01_Research](./Harness_Step01_Research/README.md) | Using a ChatClientAgent with TodoProvider and AgentModeProvider for research, showcasing planning mode and todo management |
| [Harness_Step02_Research_WithBackgroundAgents](./Harness_Step02_Research_WithBackgroundAgents/README.md) | Using BackgroundAgentsProvider to delegate stock price lookups to a web-search background agent concurrently |
| [Harness_Step03_DataProcessing](./Harness_Step03_DataProcessing/README.md) | Using FileAccessProvider to give an agent access to CSV data files for reading, analysis, and output generation |
| [Harness_Step05_Loop](./Harness_Step05_Loop/README.md) | Wrapping a HarnessAgent with the LoopAgent decorator to re-invoke it until a configured LoopEvaluator (completion marker, predicate, AI judge, or approval-aware loop) decides to stop |
| [Harness_Step06_Freehand](./Harness_Step06_Freehand/README.md) | Minimal Freehand-inspired harness (single self-timed Docker `bash` tool, model-editable `transcript.jsonl`, usage meter) plus a verified head-to-head MAF benchmark comparing `DefaultHarness`, `LeanHarness`, and `Freehand` across model tiers |

## Choosing a harness style

The [Freehand paper](https://arxiv.org/abs/2612.02442) proposes that preset harness workflows and
tool suites help weaker models while slowing down or inflating cost on frontier models. In
[`Harness_Step06_Freehand`](./Harness_Step06_Freehand/README.md), we benchmarked this directly in
.NET across 40 externally verified trials (`gpt-5.4-mini-1`, `gpt-5.6-sol`, and `gpt-6-luna`) on
four native C# (.NET 11) tasks:

| Pattern | When to prefer it in Agent Framework | Observed MAF trade-off |
| --- | --- | --- |
| Default `HarnessAgent` (`AsHarnessAgent`) | Interactive sessions needing human-in-the-loop planning (`plan`/`execute` modes), approval-gated `FileAccessProvider` without a shell, todos, skills, and session file memory | Carries ~3.7K Turn-1 prefix tokens; pairing `FileAccessProvider` with a shell can anchor mid-tier models in repetitive file reads, and `DockerShellExecutor.DefaultTimeout` (30s) can cause retries on long commands |
| Lean `HarnessAgent` (disable unneeded providers via `HarnessAgentOptions`, size `MaxContextWindowTokens` to the real model window) | Most autonomous coding/data agents on mid-tier and frontier models when you want MAF's built-in pipeline without mutable chat transcripts | Captures most of Freehand's cost savings (~48% lower cost on `gpt-6-luna`, 100% pass rate, ~86% prompt cache hit) while avoiding premature compaction cache invalidation |
| Freehand-style `ChatClientAgent` (minimal prompt + self-timed Docker `bash` + editable `transcript.jsonl` + meter) | Isolated sandbox tasks with strong models where per-command timeouts, live cost metering, and long-horizon self-curated context matter | Lowest overall cost (42% to 68% cheaper than default `HarnessAgent`) and fastest turnaround; models made 0 transcript edits on 6 to 15 turn tasks, so editable history mainly pays off on much longer trajectories |

## Choosing a chat client

A harness agent is built on top of an `IChatClient` of your choice: `AsHarnessAgent` uses
whatever client you call it on. Pick a service, and a matching `IChatClient`, that supports
the features your agent needs. Model providers differ in which features they support, such
as tool calling or reasoning. See
[Model providers](https://learn.microsoft.com/agent-framework/integrations/by-component/model-providers)
for the available providers and how they compare.

These samples use the Responses API on a Microsoft Foundry project
(`FOUNDRY_PROJECT_ENDPOINT`), creating their client with
`projectClient.GetProjectOpenAIClient().GetResponsesClient().AsIChatClient(deploymentName)`.

## Build your own claw blog series

Samples accompanying the [*Build your own agent harness or claw with Microsoft Agent Framework*](https://devblogs.microsoft.com/agent-framework/build-your-own-claw-and-agent-harness-with-microsoft-agent-framework) blog series, which builds a personal finance assistant step by step.

| Sample | Description |
| --- | --- |
| [Claw_Step01_MeetYourClaw](./BuildYourOwnClaw/Claw_Step01_MeetYourClaw/README.md) | Post 1 — a minimal HarnessAgent with a custom `get_stock_price` tool, web search, and planning |
| [Claw_Step02_WorkingWithData](./BuildYourOwnClaw/Claw_Step02_WorkingWithData/README.md) | Post 2 — file access, approvals, and durable memory (file memory plus optional Foundry memory) |
| [Claw_Step03_ScalingCapabilities](./BuildYourOwnClaw/Claw_Step03_ScalingCapabilities/README.md) | Post 3 — scaling the claw with skills (plus optional Foundry skills), an approval-gated local shell, CodeAct, and background agents |
| [Claw_Step04_ProductionReady](./BuildYourOwnClaw/Claw_Step04_ProductionReady/README.md) | Post 4 — production-ready shared claw library with observability, opt-in Purview governance, Foundry hosted deployment, and evals |

## Foundry hosted Harness sample

The Research sample hosts a `HarnessAgent` as a Foundry hosted agent using source ZIP deployment with the default `InferenceStoredOutputAllowed = false`, so the model service never stores the conversation.

| Sample | Description |
| --- | --- |
| [Hosted-Harness-Research](../../04-hosting/FoundryHostedAgents/responses/Hosted-Harness-Research/README.md) | Hosts the research harness with web search, a browsing tool, planning, a todo loop, and session-scoped file memory |

## Security Considerations

Several harness providers extend the agent's trust boundary to external systems the developer
configures — see the security notes in the individual sample READMEs (and the XML docs on the
corresponding types) before enabling them in production:
- **`BackgroundAgentsProvider`** — delegates work to developer-supplied agents (see
  [Harness_Step02_Research_WithBackgroundAgents](./Harness_Step02_Research_WithBackgroundAgents/README.md)).
- **`AIJudgeLoopEvaluator`** (used by `LoopAgent`) — sends conversation content to a second, external
  judge chat client (see [Harness_Step05_Loop](./Harness_Step05_Loop/README.md)).
- **`AgentSkillsProvider`** with external skill sources (e.g. `UseMcpSkills`) — loads skill content,
  and potentially scripts, from a remote source (see
  [AgentSkills samples](../AgentSkills/Agent_Step06_McpBasedSkills/README.md)).
- **`SummarizationCompactionStrategy`** — used for in-loop context compaction via
  `HarnessAgentOptions.CompactionStrategy`, calls out to an LLM whose output becomes permanent chat
  history (see [Agent_Step18_CompactionPipeline](../Agents/Agent_Step18_CompactionPipeline/README.md)).

In every case, the capability is opt-in and requires explicit configuration by the developer, who is
responsible for vetting the external service, agent, skill source, or provider before enabling it.
