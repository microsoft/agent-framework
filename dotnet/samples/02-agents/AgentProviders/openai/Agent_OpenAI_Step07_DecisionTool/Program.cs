// Copyright (c) Microsoft. All rights reserved.

// This sample gives an OpenAI agent a typed decision tool backed by OpenAI's Decisions API.
// The application declares the questions in a DecisionDefinition<TResult>, binds OpenAIClient.GetDecisionsClient()
// through AsIDecisionClient(...), and exposes the definition to the agent with AsAIFunction<TState>.

#pragma warning disable MEAI001 // The decision API is experimental.
#pragma warning disable OPENAI001 // The OpenAI Responses and Decisions APIs are experimental.

using System.ComponentModel;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;
using OpenAI;
using OpenAI.Responses;

var apiKey = Environment.GetEnvironmentVariable("OPENAI_API_KEY") ?? throw new InvalidOperationException("OPENAI_API_KEY is not set.");
var chatModel = Environment.GetEnvironmentVariable("OPENAI_CHAT_MODEL_NAME") ?? "gpt-5.4-mini";
var decisionModel = Environment.GetEnvironmentVariable("OPENAI_DECISION_MODEL_NAME") ?? throw new InvalidOperationException("OPENAI_DECISION_MODEL_NAME is not set.");

// 1. Declare the decision schema once. Each property becomes a typed question whose descriptions guide the decision model.
DecisionDefinition<TicketAnalysis> analysis = DecisionDefinition<TicketAnalysis>.Create(builder =>
{
    builder.Choice(result => result.Department);
    builder.BinaryProbability(result => result.UrgentProbability);
    builder.ExpectedScore(
        result => result.Frustration,
        [
            new("calm", "The customer is calm."),
            new("annoyed", "The customer is annoyed."),
            new("angry", "The customer is angry."),
        ]);
});

// 2. Wrap the OpenAI DecisionsClient as an IDecisionClient and expose the definition as a tool for the agent.
OpenAIClient openAIClient = new(apiKey);
using IDecisionClient decisionClient = openAIClient.GetDecisionsClient().AsIDecisionClient(decisionModel);

var toolOptions = new AIFunctionFactoryOptions
{
    Name = "analyze_ticket",
    Description = "Classifies a support ticket: the department that should handle it, the probability that it is urgent, and how frustrated the customer is.",
};
AIFunction analyzeTicket = analysis.AsAIFunction<SupportTicket>(decisionClient, toolOptions);

// 3. Create the OpenAI Responses agent with the typed decision tool.
const string Instructions = """
    You triage customer support tickets. For each ticket, call analyze_ticket with the ticket text, then reply in one
    line with the department, whether the ticket is urgent (when the urgent probability is above 0.5), and the
    frustration score (0 is calm, 1 annoyed, 2 angry).
    """;

AIAgent agent = openAIClient
    .GetResponsesClient()
    .AsAIAgent(model: chatModel, instructions: Instructions, name: "TicketTriage", tools: [analyzeTicket]);

string[] tickets =
[
    "I've been trying to connect my Stripe account for 3 days and the integration keeps failing. I'm losing sales. Please help ASAP.",
    "Hi, could you send me a copy of last month's invoice when you get a chance? Thanks!",
];

foreach (string ticket in tickets)
{
    AgentResponse response = await agent.RunAsync(ticket);

    Console.WriteLine($"Ticket: {ticket}");
    foreach (FunctionResultContent result in response.Messages.SelectMany(static m => m.Contents).OfType<FunctionResultContent>())
    {
        Console.WriteLine($"Tool result: {result.Result}");
    }

    Console.WriteLine($"Agent: {response.Text}");
    Console.WriteLine();
}

#pragma warning disable CA1812 // SupportTicket is the tool argument, and TicketAnalysis is created from the answers.

/// <summary>The tool's input: the ticket that the agent passes.</summary>
internal sealed record SupportTicket([Description("The ticket text, as the customer wrote it.")] string Text);

/// <summary>The teams that handle tickets. Each description tells the decision model what belongs to the team.</summary>
internal enum Department
{
    [Description("Payments, invoices, refunds, and charges.")]
    Billing,

    [Description("Bugs, outages, errors, and integrations.")]
    Technical,

    [Description("Plans, pricing, upgrades, and new purchases.")]
    Sales,
}

/// <summary>The tool's result. Each description is the instruction of the question that fills the property.</summary>
internal sealed record TicketAnalysis(
    [Description("Which team should handle the ticket?")] Department Department,
    [Description("Does the ticket need urgent attention?")] double UrgentProbability,
    [Description("How frustrated is the customer who wrote the ticket?")] double Frustration);
#pragma warning restore CA1812
