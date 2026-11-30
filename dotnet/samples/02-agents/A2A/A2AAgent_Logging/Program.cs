// Copyright (c) Microsoft. All rights reserved.

// This sample shows how to enable console logging for an A2A agent and its protocol diagnostics.

using A2A;
using Microsoft.Agents.AI;
using Microsoft.Extensions.Logging;

var a2aAgentHost = Environment.GetEnvironmentVariable("A2A_AGENT_HOST") ?? throw new InvalidOperationException("A2A_AGENT_HOST is not set.");

using var loggerFactory = LoggerFactory.Create(builder =>
{
    builder.AddConsole();
    builder.SetMinimumLevel(LogLevel.Debug);
});

A2ACardResolver agentCardResolver = new(new Uri(a2aAgentHost));
// Only allow the agent card to point to the same host we fetched it from.
AIAgent a2aAgent = await agentCardResolver.GetAIAgentAsync([new Uri(a2aAgentHost).Host], loggerFactory: loggerFactory);

AIAgent agent = a2aAgent
    .AsBuilder()
    .UseLogging(loggerFactory)
    .Build();

AgentResponse response = await agent.RunAsync("Tell me a joke about a pirate.");
Console.WriteLine(response);
