# Agent with Microsoft Foundry Local

This sample demonstrates how to run an `AIAgent` against on-device models hosted by [Microsoft Foundry Local](https://learn.microsoft.com/azure/foundry-local/) using the existing `Microsoft.Agents.AI.OpenAI` integration.

Because Foundry Local exposes an OpenAI-compatible local HTTP service (`/v1`), no dedicated Agent Framework Foundry Local package is required. The sample shows both:

- **OpenAI Responses API** (`openAIClient.GetResponsesClient().AsAIAgent(...)`) with function calling and streaming
- **OpenAI Chat Completions API** (`openAIClient.GetChatClient(modelId).AsAIAgent(...)`) with function calling and streaming

> **Tip:** The OpenAI Responses API on Foundry Local 2.5+ also supports schema-enforced structured outputs (`RunAsync<T>()`) and server-stored multi-turn state (`previous_response_id`), whereas `/v1/chat/completions` currently supports `json_object` mode rather than OpenAI's named `json_schema` envelope.

## Prerequisites

- .NET 10 SDK or later
- No separate Foundry Local CLI installation is required; the `Microsoft.AI.Foundry.Local` NuGet package embeds the local runtime and downloads the model on first run.

## Configuration

Optionally set `FOUNDRY_LOCAL_MODEL` to any model alias in the Foundry Local catalog that supports tool calling (defaults to `qwen2.5-1.5b`):

```powershell
$env:FOUNDRY_LOCAL_MODEL="qwen2.5-1.5b"
```

> **Using an external Foundry Local service:** If you already run Foundry Local via the Foundry Local CLI (`foundry service start`), you do not need the `Microsoft.AI.Foundry.Local` package at all; simply point `OpenAIClientOptions.Endpoint` at your running `<endpoint>/v1` URL and call `.GetResponsesClient().AsAIAgent(...)` or `.GetChatClient(modelId).AsAIAgent(...)`.

## Running the sample

```powershell
dotnet run
```

The first run downloads the selected model to the local Foundry Local cache; subsequent runs load it directly from cache.
