// Copyright (c) Microsoft. All rights reserved.

// Structure-preserving tool result reduction
//
// This sample demonstrates how to use ToolResultReductionCompactionStrategy with a builder-level
// CompactionProvider so large structured tool outputs (such as retrieval/RAG search results) are
// selectively reduced when a CompactionTrigger fires, while:
//   1. Keeping assistant FunctionCallContent and tool FunctionResultContent pairing intact.
//   2. Preserving full, unreduced tool results in stored chat history (InMemoryChatHistoryProvider).
//   3. Composing ahead of ToolResultCompactionStrategy in a PipelineCompactionStrategy.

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
AIProjectClient aiProjectClient = new(new Uri(endpoint), new DefaultAzureCredential());
// Disable server-side stored Responses output so conversation history stays locally managed
// and CompactionProvider receives full tool-call/result pairs on every loop iteration.
IChatClient chatClient = aiProjectClient.GetProjectOpenAIClient().GetResponsesClient().AsIChatClientWithStoredOutputDisabled(deploymentName);

// Simulated retrieval tool returning a large ranked JSON payload (marshaled as JsonElement by AIFunctionFactory).
[Description("Search the architecture knowledge base and return ranked document chunks with relevance scores.")]
static string SearchKnowledgeBase([Description("The search query.")] string query)
{
    var chunks = Enumerable.Range(1, 12).Select(i => new
    {
        id = $"doc-{i:D2}",
        score = Math.Round(1.0 - (i * 0.06), 2),
        title = $"Architecture Note #{i} ({query})",
        excerpt = $"Detailed excerpt for '{query}' from section {i}. " +
                  string.Join(" ", Enumerable.Repeat($"Guidance about {query} and context retention in section {i}.", 6)),
    });

    return JsonSerializer.Serialize(chunks);
}

// Per-tool reducer: keep only the top 3 highest-scoring chunks when tokens exceed the budget,
// leaving the assistant tool call and tool result pairing intact.
ToolResultReductionCompactionStrategy reductionStrategy = new(
    new Dictionary<string, ToolResultReducer>(StringComparer.OrdinalIgnoreCase)
    {
        [nameof(SearchKnowledgeBase)] = (context, _) =>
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

                List<string> topChunks =
                [
                    .. doc.RootElement
                        .EnumerateArray()
                        .OrderByDescending(e => e.TryGetProperty("score", out JsonElement score) ? score.GetDouble() : 0.0)
                        .Take(3)
                        .Select(e => e.GetRawText()),
                ];

                string reducedJson = "[" + string.Join(",", topChunks) + "]";
                object? queryArg = context.FunctionCall.Arguments?.TryGetValue("query", out object? q) is true ? q : null;

                Console.ForegroundColor = ConsoleColor.Yellow;
                Console.WriteLine($"  [Reducer] {context.ToolName}(query={queryArg}): {rawJson.Length} -> {reducedJson.Length} chars (tokens before: {context.Index.IncludedTokenCount})");
                Console.ResetColor();

                return new ValueTask<FunctionResultContent?>(context.CreateReducedResult(reducedJson));
            }
        },
    },
    trigger: CompactionTriggers.TokensExceed(600));

// Compose structure-preserving reduction ahead of summary collapse and emergency truncation.
PipelineCompactionStrategy pipeline = new(
    reductionStrategy,
    new ToolResultCompactionStrategy(CompactionTriggers.TokensExceed(4000), minimumPreservedGroups: 2),
    new TruncationCompactionStrategy(CompactionTriggers.TokensExceed(12_000), minimumPreservedGroups: 2));

AIAgent agent = chatClient
    .AsBuilder()
    // Builder-level CompactionProvider runs before every inner chat call (including tool-loop iterations)
    // while keeping full, unreduced messages intact in the agent's ChatHistoryProvider.
    .UseAIContextProviders(new CompactionProvider(pipeline))
    .BuildAIAgent(new ChatClientAgentOptions
    {
        Name = "KnowledgeAssistant",
        ChatOptions = new ChatOptions
        {
            Instructions =
                """
                You are a concise architecture assistant.
                Always use SearchKnowledgeBase to answer questions about system design topics.
                Cite the document IDs you used.
                """,
            Tools = [AIFunctionFactory.Create(SearchKnowledgeBase, nameof(SearchKnowledgeBase))],
        },
    });

AgentSession session = await agent.CreateSessionAsync();

string[] prompts =
[
    "Search our architecture docs for compaction strategy best practices.",
    "Now search for prompt caching considerations with tool loops.",
    "Summarize the top document IDs we found across both searches.",
];

foreach (string prompt in prompts)
{
    Console.ForegroundColor = ConsoleColor.Cyan;
    Console.WriteLine($"\n[User] {prompt}");
    Console.ResetColor();

    AgentResponse response = await agent.RunAsync(prompt, session);

    Console.ForegroundColor = ConsoleColor.Green;
    Console.WriteLine($"[Agent] {response.Text}");
    Console.ResetColor();
}

// Inspect stored chat history to verify full unreduced tool results remain preserved.
if (session.TryGetInMemoryChatHistory(out List<ChatMessage>? history) && history is not null)
{
    Console.ForegroundColor = ConsoleColor.Cyan;
    Console.WriteLine($"\nStored chat history messages: {history.Count}");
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
