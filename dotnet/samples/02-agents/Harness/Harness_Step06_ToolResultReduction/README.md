# Harness Agent with Structure-Preserving Tool Result Reduction

This sample demonstrates how to plug `ToolResultReductionCompactionStrategy` into `HarnessAgentOptions.CompactionStrategy` so oversized tool results are reduced during the harness function-calling loop without breaking tool-call/result parity.

## What This Sample Shows

- **Custom `HarnessAgentOptions.CompactionStrategy`**: chains `ToolResultReductionCompactionStrategy`, `ToolResultCompactionStrategy`, and `TruncationCompactionStrategy` inside a `PipelineCompactionStrategy`
- **Per-tool and fallback reducers**: registers a domain-specific JSON relevance filter for `SearchDocuments` alongside a `defaultReducer` character cap for any other verbose tool
- **Preserving unreduced chat history**: uses `AsIChatClientWithStoredOutputDisabled(...)` so conversation history stays locally managed and passes an explicit `InMemoryChatHistoryProvider` (without a storage `ChatReducer`) so `PerServiceCallChatHistoryPersistingChatClient` retains full tool results in stored history while `CompactionProvider` sends reduced results to the model on every loop iteration

## Prerequisites

1. .NET 10 SDK or later
2. A Microsoft Foundry project with a deployed model (for example `gpt-5.4-mini`)
3. Azure CLI installed and authenticated (`az login`)

## Environment Variables

```powershell
$env:FOUNDRY_PROJECT_ENDPOINT="https://your-account.services.ai.azure.com/api/projects/your-project" # Required
$env:FOUNDRY_MODEL="gpt-5.4-mini"                                                                      # Optional, defaults to gpt-5.4-mini
```

## Running the Sample

```powershell
cd dotnet
dotnet run --project samples/02-agents/Harness/Harness_Step06_ToolResultReduction
```

## Expected Behavior

The harness runs three turns, calling `SearchDocuments` (which returns 10 ranked passages). When the token threshold fires, the reducer keeps the top 3 passages for the model while keeping assistant call and tool result `CallId` pairing intact. At the end of the run, the sample prints the stored history lengths to show that full unreduced payloads remain in `InMemoryChatHistoryProvider`.

## Security Considerations

Reducers supplied to `ToolResultReductionCompactionStrategy` transform tool results before they enter the model's context. If a reducer calls an external model or service, treat that service with the same trust requirements as the primary model.
