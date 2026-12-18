// Copyright (c) Microsoft. All rights reserved.

// HarnessAgent with structure-preserving tool result reduction
//
// This sample demonstrates how to configure HarnessAgentOptions.CompactionStrategy with a
// PipelineCompactionStrategy that runs ToolResultReductionCompactionStrategy before
// ToolResultCompactionStrategy and TruncationCompactionStrategy:
//   1. ToolResultReductionCompactionStrategy shrinks large retrieval results (and caps any other
//      oversized tool result via defaultReducer) while preserving tool-call/result CallId parity.
//   2. ToolResultCompactionStrategy collapses older tool-call groups into concise summaries when
//      a higher token threshold is reached.
//   3. Passing an explicit InMemoryChatHistoryProvider (without a storage ChatReducer) preserves
//      the full, unreduced tool outputs in chat history while every in-loop model call receives
//      the compacted view.

#pragma warning disable OPENAI001 // Suppress experimental API warnings for Responses API usage.
#pragma warning disable MAAI001  // Suppress experimental API warnings for Agents AI experiments.

using System.ClientModel.Primitives;
using System.ComponentModel;
using System.Text.Json;
using Azure.AI.Extensions.OpenAI;
using Azure.AI.Projects;
using Azure.Identity;
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.Compaction;
using Microsoft.Extensions.AI;

var endpoint = Environment.GetEnvironmentVariable("FOUNDRY_PROJECT_ENDPOINT") ?? throw new InvalidOperationException("FOUNDRY_PROJECT_ENDPOINT is not set.");
var deploymentName = Environment.GetEnvironmentVariable("FOUNDRY_MODEL") ?? "gpt-5.4-mini";

// WARNING: DefaultAzureCredential is convenient for development but requires careful consideration in production.
// In production, consider using a specific credential (e.g., ManagedIdentityCredential) to avoid
// latency issues, unintended credential probing, and potential security risks from fallback mechanisms.
AIProjectClient projectClient = new(
    new Uri(endpoint),
    new DefaultAzureCredential(),
    new AIProjectClientOptions { RetryPolicy = new ClientRetryPolicy(3) });

// Disable server-side stored Responses output so HarnessAgent keeps history locally managed
// and CompactionProvider runs on every in-loop model call.
IChatClient chatClient = projectClient.GetProjectOpenAIClient().GetResponsesClient().AsIChatClientWithStoredOutputDisabled(deploymentName);

// Configure a per-tool reducer for SearchDocuments plus a fallback defaultReducer for any other verbose tool.
ToolResultReductionCompactionStrategy reductionStrategy = new(
    new Dictionary<string, ToolResultReducer>(StringComparer.OrdinalIgnoreCase)
    {
        [nameof(ResearchTools.SearchDocuments)] = (context, _) =>
        {
            string? rawJson = context.GetResultAsString();
            if (string.IsNullOrWhiteSpace(rawJson))
            {
                return new ValueTask<FunctionResultContent?>((FunctionResultContent?)null);
            }

            JsonDocument doc;
            try
            {
                doc = JsonDocument.Parse(rawJson);
            }
            catch (JsonException)
            {
                // Leave non-JSON payloads (such as tool error text) untouched.
                return new ValueTask<FunctionResultContent?>((FunctionResultContent?)null);
            }

            using (doc)
            {
                if (doc.RootElement.ValueKind != JsonValueKind.Array || doc.RootElement.GetArrayLength() <= 3)
                {
                    return new ValueTask<FunctionResultContent?>((FunctionResultContent?)null);
                }

                List<string> topThree =
                [
                    .. doc.RootElement
                        .EnumerateArray()
                        .OrderByDescending(e => e.TryGetProperty("relevance", out JsonElement rel) ? rel.GetDouble() : 0.0)
                        .Take(3)
                        .Select(e => e.GetRawText()),
                ];

                string reducedJson = "[" + string.Join(",", topThree) + "]";
                Console.ForegroundColor = ConsoleColor.Yellow;
                Console.WriteLine($"  [Harness Reducer] {context.ToolName} (CallId={context.CallId}): {rawJson.Length} -> {reducedJson.Length} chars");
                Console.ResetColor();

                return new ValueTask<FunctionResultContent?>(context.CreateReducedResult(reducedJson));
            }
        },
    },
    trigger: CompactionTriggers.TokensExceed(600),
    minimumPreservedGroups: 0,
    target: null,
    defaultReducer: (context, _) =>
    {
        const int MaxFallbackChars = 500;
        string? raw = context.GetResultAsString();
        if (raw is null || raw.Length <= MaxFallbackChars)
        {
            return new ValueTask<FunctionResultContent?>((FunctionResultContent?)null);
        }

        string truncated = raw[..MaxFallbackChars] + "... [reduced]";
        Console.ForegroundColor = ConsoleColor.Yellow;
        Console.WriteLine($"  [Harness Fallback Reducer] {context.ToolName}: {raw.Length} -> {truncated.Length} chars");
        Console.ResetColor();

        return new ValueTask<FunctionResultContent?>(context.CreateReducedResult(truncated));
    });

PipelineCompactionStrategy compactionPipeline = new(
    reductionStrategy,
    new ToolResultCompactionStrategy(CompactionTriggers.TokensExceed(4000), minimumPreservedGroups: 2),
    new TruncationCompactionStrategy(CompactionTriggers.TokensExceed(12_000), minimumPreservedGroups: 2));

AIAgent harnessAgent = chatClient.AsHarnessAgent(new HarnessAgentOptions
{
    Name = "research-harness",
    CompactionStrategy = compactionPipeline,
    // Supply an explicit InMemoryChatHistoryProvider without a storage ChatReducer so full
    // tool outputs remain stored in history while in-loop model calls receive reduced results.
    ChatHistoryProvider = new InMemoryChatHistoryProvider(),
    DisableAgentModeProvider = true,
    DisableTodoProvider = true,
    DisableFileMemory = true,
    DisableWebSearch = true,
    DisableAgentSkillsProvider = true,
    ChatOptions = new ChatOptions
    {
        Instructions =
            """
            You are a technical research assistant.
            Use SearchDocuments to gather evidence and cite document IDs in your answers.
            """,
        Tools =
        [
            AIFunctionFactory.Create(ResearchTools.SearchDocuments, nameof(ResearchTools.SearchDocuments)),
        ],
    },
});

AgentSession session = await harnessAgent.CreateSessionAsync();

string[] prompts =
[
    "Search our corpus for guidance on preserving tool-call parity during compaction.",
    "Now search for guidance on incremental message index updates across turns.",
    "Give a short synthesis of the top document IDs from both searches.",
];

foreach (string prompt in prompts)
{
    Console.ForegroundColor = ConsoleColor.Cyan;
    Console.WriteLine($"\n[User] {prompt}");
    Console.ResetColor();

    AgentResponse response = await harnessAgent.RunAsync(prompt, session);

    Console.ForegroundColor = ConsoleColor.Green;
    Console.WriteLine($"[HarnessAgent] {response.Text}");
    Console.ResetColor();
}

// Verify full unreduced tool results were preserved in the HarnessAgent's InMemoryChatHistoryProvider.
if (session.TryGetInMemoryChatHistory(out List<ChatMessage>? history) && history is not null)
{
    Console.ForegroundColor = ConsoleColor.Cyan;
    Console.WriteLine($"\nStored HarnessAgent chat history messages: {history.Count}");
    foreach (ChatMessage toolMsg in history.Where(m => m.Role == ChatRole.Tool))
    {
        foreach (FunctionResultContent result in toolMsg.Contents.OfType<FunctionResultContent>())
        {
            string stored = result.Result is JsonElement je && je.ValueKind == JsonValueKind.String
                ? je.GetString() ?? string.Empty
                : result.Result?.ToString() ?? string.Empty;
            Console.WriteLine($"  Stored tool result (CallId={result.CallId}): {stored.Length} chars (full unreduced payload)");
        }
    }

    Console.ResetColor();
}

/// <summary>Tools used by the harness tool-result reduction demo.</summary>
internal static class ResearchTools
{
    [Description("Search the internal research corpus and return ranked passages with relevance scores.")]
    public static string SearchDocuments([Description("The topic to search for.")] string topic)
    {
        var passages = Enumerable.Range(1, 10).Select(i => new
        {
            id = $"paper-{i:D2}",
            relevance = Math.Round(0.98 - (i * 0.07), 2),
            topic,
            body = string.Join(" ", Enumerable.Repeat($"Research notes about {topic} from passage {i}.", 7)),
        });

        return JsonSerializer.Serialize(passages);
    }
}
