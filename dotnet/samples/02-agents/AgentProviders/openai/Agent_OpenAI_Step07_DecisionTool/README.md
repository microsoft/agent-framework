# OpenAI Decision Tool

This sample gives an OpenAI Responses agent a typed decision tool backed by OpenAI's Decisions API through the
provider-neutral `IDecisionClient` abstraction proposed for Microsoft.Extensions.AI
([dotnet/extensions#7795](https://github.com/dotnet/extensions/pull/7795),
[#7796](https://github.com/dotnet/extensions/pull/7796), and
[#7957](https://github.com/dotnet/extensions/pull/7957)).

## How it works

1. `DecisionDefinition<TicketAnalysis>` declares a `Choice` question for `Department`, a `BinaryProbability` question
   for `UrgentProbability`, and an `ExpectedScore` question for `Frustration`.
2. `openAIClient.GetDecisionsClient().AsIDecisionClient(decisionModel)` adapts the OpenAI SDK `DecisionsClient` to
   `IDecisionClient`.
3. `analysis.AsAIFunction<SupportTicket>(decisionClient, toolOptions)` exposes the decision definition as an
   `AIFunction` tool attached to an OpenAI Responses `AIAgent`.

## Prerequisites

- .NET 10 SDK or later
- An OpenAI API key with access to a chat model and a decision-capable model

Set the environment variables:

```powershell
$env:OPENAI_API_KEY="your-openai-api-key"
$env:OPENAI_CHAT_MODEL_NAME="gpt-5.4-mini"            # Optional, defaults to gpt-5.4-mini
$env:OPENAI_DECISION_MODEL_NAME="your-decision-model" # Required decision-capable model ID
```

## Running the sample

```powershell
dotnet run
```

For each support ticket, the sample prints the structured tool result returned by the OpenAI Decisions API and the
agent's one-line triage reply.
