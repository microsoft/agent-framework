# Structure-Preserving Tool Result Reduction

This sample demonstrates how to use `ToolResultReductionCompactionStrategy` with a builder-level `CompactionProvider` to shrink oversized structured tool results under a `CompactionTrigger` without breaking assistant tool-call and tool-result message pairing.

## What This Sample Shows

- **`ToolResultReductionCompactionStrategy`**: applies per-tool `ToolResultReducer` callbacks when `CompactionTriggers.TokensExceed(...)` fires while keeping the `CompactionGroupKind.ToolCall` structure and `CallId` parity intact
- **`ToolResultReductionContext`**: exposes the tool name, `FunctionCallContent` (including arguments), `FunctionResultContent`, `GetResultAsString()` (for `JsonElement` results produced by `AIFunctionFactory`), `CompactionMessageGroup`, `CompactionMessageIndex`, and `CreateReducedResult(...)`
- **Pipeline composition**: places `ToolResultReductionCompactionStrategy` ahead of `ToolResultCompactionStrategy` and `TruncationCompactionStrategy` in a `PipelineCompactionStrategy`
- **Full history preservation**: uses `AsIChatClientWithStoredOutputDisabled(...)` so conversation history stays locally managed, and registers `CompactionProvider` on `ChatClientBuilder.UseAIContextProviders(...)` so the model sees the reduced payload while `InMemoryChatHistoryProvider` retains the complete, unreduced tool results

## Prerequisites

- .NET 10 SDK or later
- Microsoft Foundry project endpoint and model configured
- Azure CLI installed and authenticated (`az login`)

## Environment Variables

```powershell
$env:FOUNDRY_PROJECT_ENDPOINT="https://your-account.services.ai.azure.com/api/projects/your-project" # Required
$env:FOUNDRY_MODEL="gpt-5.4-mini"                                                                      # Optional, defaults to gpt-5.4-mini
```

## Running the Sample

```powershell
cd dotnet
dotnet run --project samples/02-agents/Agents/Agent_Step25_ToolResultReduction
```

## Expected Behavior

Across three turns, the agent invokes `SearchKnowledgeBase`, which returns 12 ranked JSON chunks. When the token trigger fires, the reducer trims the payload sent to the model down to the top 3 highest-scoring chunks while keeping the assistant call and tool result paired. At the end of the run, the sample prints the stored history sizes to confirm that `InMemoryChatHistoryProvider` preserved the full unreduced payloads.

## Security Considerations

`ToolResultReductionCompactionStrategy` runs developer-supplied reducer code on tool outputs before they are forwarded to the model. If a reducer delegates to an external service or LLM, apply the same trust boundary requirements as the primary model because the reduced payload enters the conversation context.
