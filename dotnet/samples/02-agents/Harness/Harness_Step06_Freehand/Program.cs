// Copyright (c) Microsoft. All rights reserved.

// Minimal Freehand-inspired harness sample and MAF HarnessAgent benchmark in C#.
//
// Based on "Freehand: The Bitter Lesson Comes to Agent Harnesses" (arXiv:2612.02442;
// https://microsoft.github.io/FreeHand/). Demonstrates composing the three Freehand levers
// using existing Microsoft Agent Framework building blocks:
//
//   1. A shell: one `bash(command, timeout_s)` tool backed by DockerShellExecutor in an offline
//      .NET 11 SDK container, using GNU timeout inside the container for model-chosen per-call timeouts.
//   2. Model-editable memory: conversation history stored as JSON Lines (`transcript.jsonl`) inside
//      the workspace by `FileChatHistoryProvider`, reloaded on every service call via
//      `PerServiceCallChatHistoryPersistingChatClient` with `StoredOutputEnabled = false`.
//   3. A meter: `UsageMeterChatClient` inner to history persistence so pre-call budget and context
//      checks inspect the reconstructed (and model-edited) transcript, plus a one-line status footer
//      appended to every tool result.
//
// Modes:
//   dotnet run                       Run the single Freehand demo on the native C# ledger task.
//   dotnet run -- --verify-scenarios Offline self-check confirming all 4 scenarios start failing.
//   dotnet run -- --benchmark        Compare Freehand vs DefaultHarness vs LeanHarness across models and tasks.
//
// Environment variables:
//   FOUNDRY_PROJECT_ENDPOINT - Microsoft Foundry project endpoint.
//   FOUNDRY_MODEL            - Default model deployment name (used in demo mode).

using System.ClientModel.Primitives;
using Azure.AI.Projects;
using Azure.Identity;
using Harness_Step06_Freehand;
using Harness_Step06_Freehand.Scenarios;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;

if (args.Any(a => string.Equals(a, "--verify-scenarios", StringComparison.OrdinalIgnoreCase)))
{
    return await BenchmarkRunner.VerifyScenariosAsync();
}

string endpoint = Environment.GetEnvironmentVariable("FOUNDRY_PROJECT_ENDPOINT")
    ?? throw new InvalidOperationException("FOUNDRY_PROJECT_ENDPOINT is not set.");
string defaultModel = Environment.GetEnvironmentVariable("FOUNDRY_MODEL") ?? "gpt-5.4-mini-1";

// WARNING: DefaultAzureCredential is convenient for development but requires careful consideration in production.
// In production, consider using a specific credential (e.g., ManagedIdentityCredential) to avoid
// latency issues, unintended credential probing, and potential security risks from fallback mechanisms.
AIProjectClient projectClient = new(
    new Uri(endpoint),
    new DefaultAzureCredential(),
    new AIProjectClientOptions { RetryPolicy = new ClientRetryPolicy(6) });

if (args.Any(a => string.Equals(a, "--benchmark", StringComparison.OrdinalIgnoreCase)))
{
    List<string> models = ParseCsvArg(args, "--models", [defaultModel]);
    List<HarnessArm> arms = ParseArmsArg(args, "--arms");
    List<IBenchmarkScenario> scenarios = ParseScenariosArg(args, "--tasks");
    int rounds = ParseIntArg(args, "--rounds", defaultValue: 1);
    int? contextWindowOverride = ParseOptionalIntArg(args, "--context-window");
    ReasoningEffort? effort = ParseEffortArg(args, "--effort");
    string outDir = GetArgValue(args, "--out") ?? Path.Join(Path.GetTempPath(), $"freehand-maf-bench-{DateTime.UtcNow:yyyyMMdd-HHmmss}");

    await BenchmarkRunner.RunMatrixAsync(
        projectClient,
        models,
        arms,
        scenarios,
        rounds,
        effort,
        outDir,
        contextWindowOverride);
    return 0;
}

return await RunSingleFreehandDemoAsync(projectClient, defaultModel);

static async Task<int> RunSingleFreehandDemoAsync(AIProjectClient projectClient, string modelDeployment)
{
    LedgerRepairScenario scenario = new();
    string workspace = Path.Join(Path.GetTempPath(), $"freehand-csharp-{Guid.NewGuid():N}");
    Directory.CreateDirectory(workspace);

    string taskPrompt = scenario.CreateWorkspace(workspace);
    Console.WriteLine($"Model:     {modelDeployment}");
    Console.WriteLine($"Workspace: {workspace}");
    Console.WriteLine($"Task:      {scenario.Title}");

    // Dispose the writable agent container and verify shutdown before host-side verification reads the workspace,
    // failing closed if the container could still be mutating files.
    BuiltHarnessRun built = await FreehandAgentFactory.CreateAsync(
        HarnessArm.Freehand,
        projectClient,
        modelDeployment,
        workspace,
        scenario.BudgetUsd,
        scenario.ContextLimitTokens,
        reasoningEffort: null,
        verboseConsole: true);
    try
    {
        AgentSession session = await built.Agent.CreateSessionAsync();
        AgentResponse response = await built.Agent.RunAsync(taskPrompt, session);
        built.Meter.StopTimer();

        Console.WriteLine($"\nFreehand:\n{response.Text}");
        Console.WriteLine(built.Meter.FormatStatusLine());
        Console.WriteLine(
            $"Transcript edits: {built.FileHistory?.ModelEditCount ?? 0} " +
            $"(reverted: {built.FileHistory?.RevertedEditCount ?? 0})");
    }
    finally
    {
        await built.DisposeAndVerifyShutdownAsync();
    }

    // Verify with an independent read-only copy of tests and data so we never rely on model self-reporting.
    VerificationResult verification = await scenario.VerifyAsync(workspace);
    Console.WriteLine($"External verification: {verification.Summary}");
    if (!verification.Passed && !string.IsNullOrWhiteSpace(verification.Details))
    {
        Console.WriteLine(verification.Details);
    }

    // The workspace is kept for inspection. Its files are model-written: do not run them on the host.
    Console.WriteLine($"Final transcript: {Path.Join(workspace, FreehandAgentFactory.TranscriptFileName)}");
    return verification.Passed ? 0 : 1;
}

static string? GetArgValue(string[] arguments, string flag)
{
    for (int i = 0; i < arguments.Length - 1; i++)
    {
        if (string.Equals(arguments[i], flag, StringComparison.OrdinalIgnoreCase))
        {
            return arguments[i + 1];
        }
    }

    return null;
}

static List<string> ParseCsvArg(string[] arguments, string flag, IReadOnlyList<string> defaults)
{
    string? raw = GetArgValue(arguments, flag);
    if (string.IsNullOrWhiteSpace(raw))
    {
        return [.. defaults];
    }

    return raw.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToList();
}

static int ParseIntArg(string[] arguments, string flag, int defaultValue)
{
    string? raw = GetArgValue(arguments, flag);
    return int.TryParse(raw, out int value) && value > 0 ? value : defaultValue;
}

static int? ParseOptionalIntArg(string[] arguments, string flag)
{
    string? raw = GetArgValue(arguments, flag);
    return int.TryParse(raw, out int value) && value > 0 ? value : null;
}

static ReasoningEffort? ParseEffortArg(string[] arguments, string flag)
{
    string? raw = GetArgValue(arguments, flag);
    if (string.IsNullOrWhiteSpace(raw))
    {
        return null;
    }

    return raw.ToUpperInvariant() switch
    {
        "NONE" => ReasoningEffort.None,
        "LOW" => ReasoningEffort.Low,
        "MEDIUM" => ReasoningEffort.Medium,
        "HIGH" => ReasoningEffort.High,
        _ => throw new ArgumentException($"Unsupported --effort value '{raw}'. Use none, low, medium, or high."),
    };
}

static List<HarnessArm> ParseArmsArg(string[] arguments, string flag)
{
    string? raw = GetArgValue(arguments, flag);
    if (string.IsNullOrWhiteSpace(raw))
    {
        return [HarnessArm.DefaultHarness, HarnessArm.LeanHarness, HarnessArm.Freehand];
    }

    List<HarnessArm> result = [];
    foreach (string token in raw.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
    {
        if (!Enum.TryParse(token, ignoreCase: true, out HarnessArm parsed))
        {
            throw new ArgumentException($"Unknown arm '{token}'. Valid values: DefaultHarness, LeanHarness, Freehand.");
        }

        result.Add(parsed);
    }

    return result;
}

static List<IBenchmarkScenario> ParseScenariosArg(string[] arguments, string flag)
{
    string? raw = GetArgValue(arguments, flag);
    if (string.IsNullOrWhiteSpace(raw))
    {
        return [.. BenchmarkRunner.AllScenarios];
    }

    Dictionary<string, IBenchmarkScenario> map = BenchmarkRunner.AllScenarios
        .ToDictionary(s => s.Id, StringComparer.OrdinalIgnoreCase);

    List<IBenchmarkScenario> result = [];
    foreach (string token in raw.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
    {
        if (!map.TryGetValue(token, out IBenchmarkScenario? scenario))
        {
            throw new ArgumentException($"Unknown task '{token}'. Valid values: {string.Join(", ", map.Keys)}.");
        }

        result.Add(scenario);
    }

    return result;
}
