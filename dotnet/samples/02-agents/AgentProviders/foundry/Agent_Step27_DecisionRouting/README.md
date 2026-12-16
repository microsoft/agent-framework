# Foundry Decision Routing

This sample routes each request of a Microsoft Foundry agent between a fast model deployment and a reasoning model
deployment using the OpenAI `DecisionsClient` obtained from `ProjectOpenAIClient` through
`GetProjectDecisionsClient().AsIDecisionClient(...)` (from `Microsoft.Extensions.AI.OpenAI`),
`DecisionDefinition<TResult>`, and `RoutingChatClient`.

## How it works

1. `DecisionDefinition<RouteDecision>` declares a `Choice` question over `Route.Fast` and `Route.Reasoning`.
2. `openAIClient.GetProjectDecisionsClient().AsIDecisionClient(decisionModel)` creates an `IDecisionClient` using
   `Microsoft.Extensions.AI.OpenAI` over the Foundry resource's OpenAI `DecisionsClient`.
3. `RoutingChatClient.Create(...)` evaluates each incoming conversation with `decisionClient.GetDecisionAsync(...)` and
   routes the request to the chosen Foundry Responses `IChatClient`.

## Prerequisites

- .NET 10 SDK or later
- A Microsoft Foundry project with chat/reasoning deployments and a decision-capable model deployment
- Azure CLI installed and authenticated (`az login`)

Set the environment variables:

```powershell
$env:FOUNDRY_PROJECT_ENDPOINT="https://your-foundry-service.services.ai.azure.com/api/projects/your-foundry-project"
$env:FOUNDRY_MODEL="gpt-5.4-mini"                   # Optional fast model, defaults to gpt-5.4-mini
$env:FOUNDRY_REASONING_MODEL="your-reasoning-model" # Optional, defaults to FOUNDRY_MODEL
$env:FOUNDRY_DECISION_MODEL="your-decision-model"   # Required decision-capable deployment
```

## Running the sample

```powershell
dotnet run
```

For each request, the sample prints the chosen route with probabilities and model deployment name, followed by the
agent's answer.
