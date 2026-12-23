// Copyright (c) Microsoft. All rights reserved.

// This sample shows how to create a Microsoft Copilot agent with shell command permissions.

using Microsoft.Agents.AI;
using Microsoft.Copilot;
using Microsoft.Copilot.Rpc;

// Permission handler that prompts the user for approval
static Task<PermissionDecision> PromptPermission(PermissionRequest request, PermissionInvocation invocation)
{
    Console.WriteLine($"\n[Permission Request: {request.Kind}]");
    Console.Write("Approve? (y/n): ");

    string? input = Console.ReadLine()?.Trim().ToUpperInvariant();
    PermissionDecision decision = input is "Y" or "YES"
                                     ? PermissionDecision.ApproveOnce()
                                     : PermissionDecision.Reject();

    return Task.FromResult(decision);
}

// Create and start a Copilot client
await using CopilotClient copilotClient = new(new CopilotClientOptions
{
    Mode = CopilotClientMode.CodingAgent,
});
await copilotClient.StartAsync();

// Create an agent with session options that enable permission handling
CreateSessionOptions sessionOptions = new()
{
    Permissions = new()
    {
        OnRequest = PromptPermission,
    },
};

AIAgent agent = copilotClient.AsAIAgent(sessionOptions, ownsClient: true);

// Toggle between streaming and non-streaming modes
bool useStreaming = true;

string prompt = "List all files in the current directory";
Console.WriteLine($"User: {prompt}\n");

if (useStreaming)
{
    await foreach (AgentResponseUpdate update in agent.RunStreamingAsync(prompt))
    {
        Console.Write(update);
    }

    Console.WriteLine();
}
else
{
    AgentResponse response = await agent.RunAsync(prompt);
    Console.WriteLine(response);
}
