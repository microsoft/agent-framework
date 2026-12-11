// Copyright (c) Microsoft. All rights reserved.

// Minimal Freehand-inspired harness sample in C#.
//
// Based on "Freehand: The Bitter Lesson Comes to Agent Harnesses" (arXiv:2612.02442;
// https://microsoft.github.io/FreeHand/). Demonstrates composing the three Freehand levers
// using existing Microsoft Agent Framework building blocks (without HarnessAgent):
//
//   1. A shell: one `bash(command, timeout_s)` tool backed by DockerShellExecutor in an offline
//      .NET 11 SDK container, using GNU timeout inside the container for model-chosen per-call timeouts.
//   2. Model-editable memory: conversation history stored as JSON Lines (`transcript.jsonl`) inside
//      the workspace by `FileChatHistoryProvider`, reloaded on every service call via
//      `RequirePerServiceCallChatHistoryPersistence = true` with server-side storage disabled (`store = false`).
//   3. A meter: composable `UsageMeterChatClient` middleware (`DelegatingChatClient`) registered via
//      `.AsBuilder().UseUsageMeter(...)` inner to per-service-call history persistence, enforcing budget
//      and estimated context limits before model dispatch and appending a one-line status footer to
//      every tool result.
//
// Environment variables:
//   FOUNDRY_PROJECT_ENDPOINT - Microsoft Foundry project endpoint.
//   FOUNDRY_MODEL            - Model deployment name (defaults to "gpt-5.4-mini").

#pragma warning disable OPENAI001 // Responses API preview types.

using System.ClientModel.Primitives;
using Azure.AI.Extensions.OpenAI;
using Azure.AI.Projects;
using Azure.Identity;
using Harness_Step06_Freehand;
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.Tools.Shell;
using Microsoft.Extensions.AI;

const double BudgetUsd = 1.00;
const int ContextLimitTokens = 32_000;
const int MaxIterations = 500;
const string TranscriptFileName = "transcript.jsonl";

string endpoint = Environment.GetEnvironmentVariable("FOUNDRY_PROJECT_ENDPOINT")
    ?? throw new InvalidOperationException("FOUNDRY_PROJECT_ENDPOINT is not set.");
string deploymentName = Environment.GetEnvironmentVariable("FOUNDRY_MODEL") ?? "gpt-5.4-mini";

string workspace = Path.Join(Path.GetTempPath(), $"freehand-csharp-{Guid.NewGuid():N}");
Directory.CreateDirectory(workspace);

string taskPrompt = LedgerScenario.Create(workspace);
Console.WriteLine($"Model:     {deploymentName}");
Console.WriteLine($"Workspace: {workspace}");

// WARNING: DefaultAzureCredential is convenient for development but requires careful consideration in production.
// In production, consider using a specific credential (e.g., ManagedIdentityCredential) to avoid
// latency issues, unintended credential probing, and potential security risks from fallback mechanisms.
AIProjectClient projectClient = new(
    new Uri(endpoint),
    new DefaultAzureCredential(),
    new AIProjectClientOptions { RetryPolicy = new ClientRetryPolicy(3) });

// Adjust ModelPricing.Default to match your provider, deployment tier, and pricing agreement.
UsageMeter meter = new(ModelPricing.Default, BudgetUsd, ContextLimitTokens);
FileChatHistoryProvider historyProvider = new(Path.Join(workspace, TranscriptFileName));

await using DockerShellExecutor shell = FreehandShell.CreateDockerExecutor(workspace);
await shell.InitializeAsync();

AIFunction bashTool = FreehandShell.CreateFreehandBashTool(shell, meter);

// Disable server-side response storage (store = false) and include encrypted reasoning content so
// local edits to transcript.jsonl remain the authoritative conversation history across model calls.
// Register UsageMeterChatClient middleware via ChatClientBuilder so it runs INNER to
// PerServiceCallChatHistoryPersistingChatClient and inspects the reconstructed (and edited) transcript.
IChatClient meteredChatClient = projectClient
    .GetProjectOpenAIClient()
    .GetResponsesClient()
    .AsIChatClientWithStoredOutputDisabled(deploymentName)
    .AsBuilder()
    .UseUsageMeter(meter)
    .Build();

ChatClientAgent agent = meteredChatClient.AsAIAgent(new ChatClientAgentOptions
{
    Name = "Freehand",
    ChatHistoryProvider = historyProvider,
    RequirePerServiceCallChatHistoryPersistence = true,
    ChatOptions = new ChatOptions
    {
        Instructions = BuildFreehandPrompt(),
        Tools = [bashTool],
    },
});

// Raise the iteration cap after construction so budget and context limits govern termination instead of a low turn cap.
FunctionInvokingChatClient ficc = agent.GetService<FunctionInvokingChatClient>()
    ?? throw new InvalidOperationException("Expected ChatClientAgent to configure a FunctionInvokingChatClient.");
ficc.MaximumIterationsPerRequest = MaxIterations;

AgentSession session = await agent.CreateSessionAsync();
AgentResponse response = await agent.RunAsync(taskPrompt, session);
meter.StopTimer();

Console.WriteLine($"\nFreehand:\n{response.Text}");
Console.WriteLine(meter.FormatStatusLine());
Console.WriteLine($"Transcript edits: {historyProvider.ModelEditCount} (reverted: {historyProvider.RevertedEditCount})");

// The workspace is kept for inspection. Its files are model-written: do not run them on the host.
Console.WriteLine($"Final transcript: {Path.Join(workspace, TranscriptFileName)}");

// A ~200-word descriptive prompt explaining only how the Freehand runtime works.
// No workflow steps, no behavioral rules, no tool-selection prescriptions, and no runtime reminders.
static string BuildFreehandPrompt() =>
    $"""
    You are running inside a minimal agent runtime in a .NET 11 SDK Linux container.

    How the runtime works:
    - You have one tool, `bash`, which runs a command in a persistent shell inside `/workspace`
      (no network access). The default timeout is {FreehandShell.DefaultTimeoutSeconds} seconds;
      pass `timeout_s` (1 to {FreehandShell.MaxTimeoutSeconds}) to override it per command.
      The working directory and exported variables persist between calls. Output above
      {FreehandShell.OutputLimitBytes:N0} bytes per stream is truncated in the middle.
    - Each turn, the runtime sends your context to the model and runs the tool calls you make.
      When you reply without calling a tool, the run ends and that reply is your final answer.
    - Your context is the JSON Lines file `/workspace/{TranscriptFileName}`. Each line is one
      serialized message (role + contents). The assistant tool-call message is saved before
      `bash` executes. If you edit the transcript during a tool call, preserve unresolved tool
      calls and both sides of every retained call/result pair; invalid edits are reverted.
      The runtime reloads your edited file before the next model call.
    - Every tool result ends with a status line: turn number, context size against the context
      limit, cumulative tokens, estimated cost against the budget, and elapsed time. The run
      stops when the budget is used up, or before a model call whose context would exceed the limit.

    Nothing else is decided for you. How you approach the task, which commands or scripts you
    write, and how you manage your context are all yours to decide.
    """;
