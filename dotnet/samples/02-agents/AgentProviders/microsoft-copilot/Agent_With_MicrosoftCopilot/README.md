# Prerequisites

> **⚠️ WARNING: Container Recommendation**
>
> Microsoft Copilot SDK in `CodingAgent` mode can execute tools and commands that may interact with your system. For safety, it is strongly recommended to run this sample in a containerized environment (e.g., Docker, Dev Container) to avoid unintended consequences to your machine.

Before you begin, ensure you have the following prerequisites:

- .NET 10 SDK or later
- GitHub Copilot authentication configured (for example via `gh auth login` or `COPILOT_GITHUB_TOKEN`)

## Setting up Microsoft Copilot SDK

The `Microsoft.Copilot.SDK` package automatically downloads and bundles the Copilot runtime during build. For more details on authentication and hosting modes, see:
https://github.com/microsoft/copilot-sdk

## Running the Sample

No additional environment variables are required if using default configuration. The sample will:

1. Create a Microsoft Copilot client in `CodingAgent` mode
2. Create an AI agent using the Microsoft Copilot SDK
3. Send a message to the agent
4. Display the response

Run the sample:

```powershell
dotnet run
```

## Advanced Usage

You can customize the agent by providing additional configuration:

```csharp
using Microsoft.Agents.AI;
using Microsoft.Copilot;

// Create and start a Copilot client
await using CopilotClient copilotClient = new(new CopilotClientOptions
{
    Mode = CopilotClientMode.CodingAgent,
});
await copilotClient.StartAsync();

// Create session options with a specific model
CreateSessionOptions sessionOptions = new()
{
    Model = "claude-opus-4.5",
    Events = new() { Streaming = false },
};

// Create an agent with custom configuration using the extension method
AIAgent agent = copilotClient.AsAIAgent(
    sessionOptions,
    ownsClient: true,
    id: "my-copilot-agent",
    name: "My Copilot Assistant",
    description: "A helpful AI assistant powered by Microsoft Copilot"
);

// Use the agent - ask it to write code for us
AgentResponse response = await agent.RunAsync("Write a small .NET 10 C# hello world single file application");
Console.WriteLine(response);
```

## Approving or denying tool execution

The Microsoft Copilot SDK owns the tool-calling loop for this provider, so approval is enforced through the SDK's
native pre-execution hook rather than the Agent Framework chat-client approval round-trip.

When you register a tool wrapped in `ApprovalRequiredAIFunction`, `MicrosoftCopilotAgent` installs a default
`Hooks.Handlers.OnPreToolUse` hook that returns `"ask"` for that tool and defers (`null`) for all other tools.
The `"ask"` decision routes to your `Permissions.OnRequest` handler, where you approve or deny the call:

```csharp
using Microsoft.Copilot;
using Microsoft.Copilot.Rpc;

AIFunction deleteFile = AIFunctionFactory.Create(DeleteFile, "DeleteFile", "Deletes a file.");

CreateSessionOptions sessionOptions = new()
{
    // Wrapping the tool marks it approval-required; the agent turns this into an "ask" at OnPreToolUse.
    Tools = new()
    {
        Definitions = [new ApprovalRequiredAIFunction(deleteFile)],
    },

    // Permissions.OnRequest decides the "asked" tools (and Copilot's built-in shell/file/URL prompts).
    Permissions = new()
    {
        OnRequest = (request, invocation) =>
        {
            // Surface to a human, check policy, etc.
            bool approved = AskHuman(request);
            return Task.FromResult(approved
                ? PermissionDecision.ApproveOnce()
                : PermissionDecision.Reject("Denied by user."));
        },
    },
};
```

> **⚠️ If you provide your own `Hooks.Handlers.OnPreToolUse` hook**, it takes precedence and the agent does **not** install its
> default approval hook. In that case **you are fully responsible** for enforcing approval, including for any
> `ApprovalRequiredAIFunction` you register (e.g. by returning a `"deny"` or `"ask"` `PreToolUseHookOutput`). The
> agent logs a warning when it detects an approval-required tool that your hook must handle.

## Streaming Responses

To get streaming responses:

```csharp
await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("Write a C# function to calculate Fibonacci numbers"))
{
    Console.Write(update.Text);
}
```
