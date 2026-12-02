# Routing an agent's requests with a System One decision model

This sample routes each request of an agent to a fast model or a reasoning model, and a System One decision model
(`Microsoft-Decision-1.1` on Microsoft Foundry by default) chooses the route. It combines `RoutingChatClient` from
Microsoft.Extensions.AI with the decision API proposed for Microsoft.Extensions.AI
([dotnet/extensions#7795](https://github.com/dotnet/extensions/pull/7795) and
[#7796](https://github.com/dotnet/extensions/pull/7796)), which `Microsoft.Agents.AI.Abstractions` (Layer 1) and
`Microsoft.Agents.AI` (Layer 2) carry until it ships. It adapts the community `TypeSafe.AI.Sdk` NuGet package to
`IDecisionClient` via the shared sample-local [`SystemOneDecisionClient`](../SystemOneDecisionClient.cs).

## How it works

The route is a Choice among the values of an enum, whose descriptions say when to pick each one:

```csharp
internal enum Route
{
    [Description("Short, routine requests where a quick answer is enough.")]
    Fast,

    [Description("Requests that need multi-step analysis, comparisons, or careful planning.")]
    Reasoning,
}

DecisionDefinition<RouteDecision> routing = DecisionDefinition<RouteDecision>.Create(builder => builder.Choice(decision => decision.Route));
```

`RoutingChatClient.Create` calls a selector before every model call. The selector sends the conversation to the
decision client, and returns the chat client of the chosen route:

```csharp
using IDecisionClient decisionClient = SystemOneDecisionClient.CreateForFoundry(endpointUri, credential, systemOneModel);
RoutingChatClient router = RoutingChatClient.Create(async (context, cancellationToken) =>
{
    var state = new RoutingState([.. context.Messages.Select(message => new RoutingMessage(message.Role.Value, message.Text))]);
    DecisionResponse<RouteDecision> decision = await decisionClient.GetDecisionAsync(state, routing, cancellationToken: cancellationToken);
    return clients[decision.Result.Route];
});

AIAgent agent = router.AsAIAgent(name: "Assistant", instructions: "...");
```

The agent knows nothing about the routing. The decision also returns the whole distribution (`GetDistribution`), so
the application can see how certain the route is, and could, for example, prefer the reasoning model when the choice
is close.

Each chat client is bound to its own deployment. `RoutingChatClient` forwards the caller's `ChatOptions`, so if your
agent sets `ChatOptions.ModelId`, make each routed client ignore or reject a model that is not its own.

## Prerequisites

- .NET 10 SDK or later
- A Microsoft Foundry project with two deployed chat models (a fast one and a reasoning one) and a
  `Microsoft-Decision-1.1` deployment (note: Azure reserves the word `microsoft` in deployment names, so deploy
  `Microsoft-Decision-1.1` under a name such as `decision-1.1`)
- Azure CLI installed and authenticated (`az login`)

Set the environment variables:

```powershell
$env:FOUNDRY_PROJECT_ENDPOINT="https://your-foundry-service.services.ai.azure.com/api/projects/your-foundry-project"
$env:FOUNDRY_MODEL="gpt-5.4-mini"              # Optional fast model, defaults to gpt-5.4-mini
$env:FOUNDRY_REASONING_MODEL="your-reasoning-model"  # Optional, defaults to FOUNDRY_MODEL
$env:FOUNDRY_SYSTEMONE_MODEL="decision-1.1"
```

To target another System One provider (such as TypeSafe at `https://api.typesafe.ai`), construct a `TypeSafeClient`
with your API key and call `AsIDecisionClient()` instead of `SystemOneDecisionClient.CreateForFoundry(...)`.

## Running the sample

```powershell
dotnet run
```

For each request, the sample prints the route with both probabilities and the model that answered, followed by the
agent's answer. A short factual question goes to the fast model, and a planning question to the reasoning model.
