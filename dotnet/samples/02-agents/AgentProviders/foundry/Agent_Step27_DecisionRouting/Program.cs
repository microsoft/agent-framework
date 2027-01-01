// Copyright (c) Microsoft. All rights reserved.

// This sample routes each request of a Microsoft Foundry agent between a fast model and a reasoning model using
// ProjectOpenAIClient.GetProjectDecisionsClient().AsIDecisionClient(...), DecisionDefinition<TResult>, and
// RoutingChatClient.

#pragma warning disable MEAI001 // RoutingChatClient and the decision API are experimental.
#pragma warning disable OPENAI001 // The OpenAI Decisions API is experimental.

using System.ComponentModel;
using Azure.AI.Extensions.OpenAI;
using Azure.AI.Projects;
using Azure.Identity;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;

var endpoint = Environment.GetEnvironmentVariable("FOUNDRY_PROJECT_ENDPOINT") ?? throw new InvalidOperationException("FOUNDRY_PROJECT_ENDPOINT is not set.");
var fastModel = Environment.GetEnvironmentVariable("FOUNDRY_MODEL") ?? "gpt-5.4-mini";
var reasoningModel = Environment.GetEnvironmentVariable("FOUNDRY_REASONING_MODEL") ?? fastModel;
var decisionModel = Environment.GetEnvironmentVariable("FOUNDRY_DECISION_MODEL") ?? throw new InvalidOperationException("FOUNDRY_DECISION_MODEL is not set.");

// 1. Declare the route decision as a typed Choice over Route.
DecisionDefinition<RouteDecision> routing = DecisionDefinition<RouteDecision>.Create(builder => builder.Choice(decision => decision.Route));

// 2. Create the Foundry project client, one Responses chat client per route, and the project's IDecisionClient.
// WARNING: DefaultAzureCredential is convenient for development but requires careful consideration in production.
// In production, consider using a specific credential (e.g., ManagedIdentityCredential) to avoid
// latency issues, unintended credential probing, and potential security risks from fallback mechanisms.
AIProjectClient projectClient = new(new Uri(endpoint), new DefaultAzureCredential());
ProjectOpenAIClient openAIClient = projectClient.GetProjectOpenAIClient();

using IChatClient fast = openAIClient.GetResponsesClient().AsIChatClientWithStoredOutputDisabled(fastModel);
using IChatClient reasoning = openAIClient.GetResponsesClient().AsIChatClientWithStoredOutputDisabled(reasoningModel);
Dictionary<Route, IChatClient> clients = new() { [Route.Fast] = fast, [Route.Reasoning] = reasoning };

using IDecisionClient decisionClient = openAIClient.GetProjectDecisionsClient().AsIDecisionClient(decisionModel);

// 3. Route each agent call by asking the decision client which model should handle the conversation.
using RoutingChatClient router = RoutingChatClient.Create(async (context, cancellationToken) =>
{
    var state = new RoutingState([.. context.Messages.Select(message => new RoutingMessage(message.Role.Value, message.Text))]);
    DecisionResponse<RouteDecision> decision = await decisionClient.GetDecisionAsync(state, routing, cancellationToken: cancellationToken);
    IReadOnlyDictionary<Route, double> distribution = decision.GetChoiceDistribution(result => result.Route);

    Route route = decision.Result.Route;
    double fastProbability = distribution.TryGetValue(Route.Fast, out double fastValue) ? fastValue : 0d;
    double reasoningProbability = distribution.TryGetValue(Route.Reasoning, out double reasoningValue) ? reasoningValue : 0d;
    Console.WriteLine($"Route: {route} (fast {fastProbability:F2}, reasoning {reasoningProbability:F2}), model {(route == Route.Fast ? fastModel : reasoningModel)}");
    return clients[route];
});

// 4. Create the agent over the routing chat client.
AIAgent agent = router.AsAIAgent(name: "Assistant", instructions: "You are a helpful assistant. Answer in at most three sentences.");

string[] requests =
[
    "What is the capital of France?",
    "We are launching a product with no sales history. Compare three ways to forecast its first-year demand, and recommend one with its main risk.",
];

foreach (string request in requests)
{
    Console.WriteLine($"User: {request}");
    AgentResponse response = await agent.RunAsync(request);
    Console.WriteLine($"Agent: {response.Text}");
    Console.WriteLine();
}

/// <summary>The routes. Each description tells the decision model when to pick the route.</summary>
internal enum Route
{
    [Description("Short, routine requests where a quick answer is enough.")]
    Fast,

    [Description("Requests that need multi-step analysis, comparisons, or careful planning.")]
    Reasoning,
}

#pragma warning disable CA1812 // RouteDecision is created from the decision answers.

/// <summary>The decision: the route for the latest user request.</summary>
internal sealed record RouteDecision([Description("Which model should answer the latest user request?")] Route Route);

#pragma warning restore CA1812

/// <summary>The state evaluated by the decision model.</summary>
internal sealed record RoutingState(IReadOnlyList<RoutingMessage> Messages);

/// <summary>One message of the conversation.</summary>
internal sealed record RoutingMessage(string Role, string Text);
