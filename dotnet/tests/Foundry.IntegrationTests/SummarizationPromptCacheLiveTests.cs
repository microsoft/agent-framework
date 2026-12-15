// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Linq;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using AgentConformance.IntegrationTests.Support;
using Azure.AI.Extensions.OpenAI;
using Azure.AI.Projects;
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.Compaction;
using Microsoft.Extensions.AI;
using Shared.IntegrationTests;

#pragma warning disable MAAI001 // Compaction and stored-output-disabled APIs are experimental.

namespace Foundry.IntegrationTests;

/// <summary>
/// Live integration tests validating that <see cref="SummarizationCompactionStrategy.PreservePromptCachePrefix"/>
/// achieves real server-side prompt-cache hits (<see cref="UsageDetails.CachedInputTokenCount"/> &gt; 0)
/// on the summarization request against a live Microsoft Foundry model deployment.
/// </summary>
public sealed class SummarizationPromptCacheLiveTests(ITestOutputHelper output)
{
    private const string SkipReason = "For manual live Foundry prompt-cache verification only.";

    private static Uri Endpoint => new(TestConfiguration.GetRequiredValue(TestSettings.AzureAIProjectEndpoint));

    private static string DeploymentName => TestConfiguration.GetRequiredValue(TestSettings.AzureAIModelDeploymentName);

    private readonly AIProjectClient _client = new(Endpoint, TestAzureCliCredentials.CreateAzureCliCredential());

    [Fact(Skip = SkipReason)]
    public async Task ResponsesApi_PreservePromptCachePrefixReusesPromptCacheAsync()
    {
        // Arrange — stateless Responses API client (store: false) so CompactionProvider manages local history
        IChatClient baseClient = this._client
            .GetProjectOpenAIClient()
            .GetProjectResponsesClient()
            .AsIChatClientWithStoredOutputDisabled(DeploymentName);

        // Act & Assert — control (false) misses cache on summary; treatment (true) hits cache across instructions + history
        (RecordedCall controlSummary, _) = await this.RunCompactionScenarioAsync(baseClient, preservePromptCachePrefix: false, label: "ResponsesAPI/Control(false)");
        (RecordedCall treatmentSummary, List<RecordedCall> treatmentCalls) = await this.RunCompactionScenarioAsync(baseClient, preservePromptCachePrefix: true, label: "ResponsesAPI/Treatment(true)");

        AssertPromptCacheSavings(controlSummary, treatmentSummary, treatmentCalls);
    }

    [Fact(Skip = SkipReason)]
    public async Task ChatCompletions_PreservePromptCachePrefixReusesPromptCacheAsync()
    {
        // Arrange — Chat Completions client targeting the same Foundry deployment
        IChatClient baseClient = this._client
            .GetProjectOpenAIClient()
            .GetChatClient(DeploymentName)
            .AsIChatClient();

        // Act & Assert — control (false) misses cache on summary; treatment (true) hits cache across instructions + history
        (RecordedCall controlSummary, _) = await this.RunCompactionScenarioAsync(baseClient, preservePromptCachePrefix: false, label: "ChatCompletions/Control(false)");
        (RecordedCall treatmentSummary, List<RecordedCall> treatmentCalls) = await this.RunCompactionScenarioAsync(baseClient, preservePromptCachePrefix: true, label: "ChatCompletions/Treatment(true)");

        AssertPromptCacheSavings(controlSummary, treatmentSummary, treatmentCalls);
    }

    [Fact(Skip = SkipReason)]
    public async Task ChatCompletions_NamedAgentWithToolCallsPreservesPromptCacheAcrossTurnsAndCompactionAsync()
    {
        // Arrange — Chat Completions client targeting Foundry with a named agent that invokes a tool returning a large (~2,000-token) payload
        IChatClient baseClient = this._client
            .GetProjectOpenAIClient()
            .GetChatClient(DeploymentName)
            .AsIChatClient();

        // Act — Control reproduces pre-#10674 behavior (UseProvidedChatClientAsIs with FICC only, no PromptCachePreservingChatClient);
        // Treatment uses default named ChatClientAgent middleware (PromptCachePreservingChatClient) + PreservePromptCachePrefix=true.
        List<RecordedCall> controlCalls = await this.RunNamedAgentToolLoopScenarioAsync(
            baseClient,
            useDefaultMiddleware: false,
            label: "ChatCompletions/NamedAgent/Control(no-PromptCachePreservingChatClient)");

        List<RecordedCall> treatmentCalls = await this.RunNamedAgentToolLoopScenarioAsync(
            baseClient,
            useDefaultMiddleware: true,
            label: "ChatCompletions/NamedAgent/Treatment(PromptCachePreservingChatClient+PreservePrefix)");

        // Assert — Calls are: #1 Turn 1 iter 1 (triggers tool call), #2 Turn 1 iter 2 (sends tool result),
        // #3 Turn 2 (replays Turn 1 tool call + large tool result), #4 Turn 3 summary, #5 Turn 3 main.
        Assert.Equal(5, controlCalls.Count);
        Assert.Equal(5, treatmentCalls.Count);

        long controlTurn1Iter1Input = controlCalls[0].InputTokens;
        long controlTurn2Cached = controlCalls[2].CachedInputTokens;

        long treatmentTurn1Iter1Input = treatmentCalls[0].InputTokens;
        long treatmentTurn2Cached = treatmentCalls[2].CachedInputTokens;
        long treatmentSummaryCached = treatmentCalls[3].CachedInputTokens;

        // Without PromptCachePreservingChatClient, AuthorName is stamped only after Turn 1 finishes, so Turn 2 diverges
        // right at the assistant tool-call message and cannot cache the large tool result from Call #2.
        Assert.True(controlTurn2Cached <= controlTurn1Iter1Input,
            $"Expected control Turn 2 cached tokens ({controlTurn2Cached}) to stop at or before Turn 1 iter 1 input ({controlTurn1Iter1Input}) due to AuthorName mismatch (all calls: {FormatCalls(controlCalls)}).");

        // With PromptCachePreservingChatClient, Turn 2 hits the cache PAST Turn 1 iter 1 (caching the tool call + 2,000-token tool result),
        // and Turn 3's prefix-preserving summarization call also hits that full cached prefix.
        Assert.True(treatmentTurn2Cached > treatmentTurn1Iter1Input,
            $"Expected treatment Turn 2 cached tokens ({treatmentTurn2Cached}) to exceed Turn 1 iter 1 input ({treatmentTurn1Iter1Input}), proving the tool call and large tool result stayed cached across turns (all calls: {FormatCalls(treatmentCalls)}).");
        Assert.True(treatmentTurn2Cached > controlTurn2Cached,
            $"Expected treatment Turn 2 cached tokens ({treatmentTurn2Cached}) to exceed control ({controlTurn2Cached}).");
        Assert.True(treatmentSummaryCached > treatmentTurn1Iter1Input,
            $"Expected treatment summarization cached tokens ({treatmentSummaryCached}) to exceed Turn 1 iter 1 input ({treatmentTurn1Iter1Input}) (all calls: {FormatCalls(treatmentCalls)}).");
    }

    private async Task<List<RecordedCall>> RunNamedAgentToolLoopScenarioAsync(
        IChatClient baseClient,
        bool useDefaultMiddleware,
        string label)
    {
        UsageRecordingChatClient recorder = new(baseClient);
        string instructions = BuildLargeUniqueInstructions(label);
        int toolInvocations = 0;

        AIFunction itineraryTool = AIFunctionFactory.Create(
            ([Description("Destination city name.")] string city) =>
            {
                toolInvocations++;
                return BuildLargeToolResult(city);
            },
            "get_detailed_itinerary",
            "Returns the complete multi-day corporate travel itinerary for a city.");

        SummarizationCompactionStrategy strategy = new(
            recorder,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };

        IChatClient agentClient = useDefaultMiddleware
            ? recorder
            : new FunctionInvokingChatClient(recorder);

        ChatClientAgent agent = new(agentClient, new ChatClientAgentOptions
        {
            Name = "TravelAdvisor",
            UseProvidedChatClientAsIs = !useDefaultMiddleware,
            ChatOptions = new()
            {
                Instructions = instructions,
                Tools = [itineraryTool],
            },
            AIContextProviders = [new CompactionProvider(strategy)],
        });

        AgentSession session = await agent.CreateSessionAsync();

        // Turn 1: force a tool call whose ~2,000-token result is cached in Call #2.
        // Turn 2: replays Turn 1 (testing whether AuthorName stays consistent on the assistant tool-call message).
        // Turn 3: triggers prefix-preserving summarization across the named agent's tool-call history.
        await agent.RunAsync("You must call the get_detailed_itinerary tool for Paris first, then summarize it in one short sentence.", session);
        await agent.RunAsync("Reply in one short sentence without calling any tools: how many hotel codes were listed for Paris?", session);
        await agent.RunAsync("Reply in one short sentence without calling any tools: what season is best to visit Oslo?", session);

        output.WriteLine($"=== {label} (calls: {recorder.Calls.Count}, toolInvocations: {toolInvocations}) ===");
        this.WriteCallSummary(recorder.Calls);

        Assert.Equal(1, toolInvocations);
        return recorder.Calls;
    }

    private static string BuildLargeToolResult(string city)
    {
        StringBuilder sb = new();
        sb.AppendLine($"Detailed corporate itinerary dossier for {city}:");
        for (int day = 1; day <= 35; day++)
        {
            sb.AppendLine($"Day {day:D2} ({city}): Morning briefing at regional office wing {day:D2}, afternoon client site inspection with badge ref BDG-{city.ToUpperInvariant()}-{day:D3}, transit voucher TRN-{day:D4}, and hotel confirmation HTL-{day:D4}.");
        }

        return sb.ToString();
    }

    private static void AssertPromptCacheSavings(RecordedCall controlSummary, RecordedCall treatmentSummary, List<RecordedCall> treatmentCalls)
    {
        long controlUncached = controlSummary.InputTokens - controlSummary.CachedInputTokens;
        long treatmentUncached = treatmentSummary.InputTokens - treatmentSummary.CachedInputTokens;

        Assert.Equal(0, controlSummary.CachedInputTokens);
        Assert.True(treatmentSummary.CachedInputTokens > 0,
            $"Expected positive CachedInputTokenCount on prefix-preserving summary call, got {treatmentSummary.CachedInputTokens} (all calls: {FormatCalls(treatmentCalls)}).");
        Assert.True(treatmentSummary.CachedInputTokens > treatmentCalls[0].InputTokens,
            $"Expected summary cached tokens ({treatmentSummary.CachedInputTokens}) to exceed Turn 1 total input ({treatmentCalls[0].InputTokens}), proving Turn 2 conversation history was also served from cache (all calls: {FormatCalls(treatmentCalls)}).");
        Assert.True(treatmentUncached < controlUncached,
            $"Expected fewer uncached input tokens with PreservePromptCachePrefix=true ({treatmentUncached}) than false ({controlUncached}) (all calls: {FormatCalls(treatmentCalls)}).");
    }

    private async Task<(RecordedCall SummaryCall, List<RecordedCall> AllCalls)> RunCompactionScenarioAsync(
        IChatClient baseClient,
        bool preservePromptCachePrefix,
        string label)
    {
        UsageRecordingChatClient recorder = new(baseClient);

        // Build a unique > 2,000-token prefix per scenario and include the same nonce in the first user turn
        // so both the control summary (which omits agent instructions) and the treatment summary are isolated
        // from earlier manual runs.
        string scenarioNonce = Guid.NewGuid().ToString("N");
        string instructions = BuildLargeUniqueInstructions(label, scenarioNonce);

        AIFunction weatherTool = AIFunctionFactory.Create(GetWeather);
        AIFunction checklistTool = AIFunctionFactory.Create(GetPackingChecklist);

        SummarizationCompactionStrategy strategy = new(
            recorder,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = preservePromptCachePrefix,
        };

        ChatClientAgent agent = new(recorder, new ChatClientAgentOptions
        {
            ChatOptions = new()
            {
                Instructions = instructions,
                Tools = [weatherTool, checklistTool],
            },
            AIContextProviders = [new CompactionProvider(strategy)],
        });

        AgentSession session = await agent.CreateSessionAsync();

        // Run 3 turns with realistic multi-paragraph itinerary notes so conversation history itself exceeds 1,500 tokens:
        // turn 1 populates cache, turn 2 extends prefix, turn 3 triggers compaction before main call #3.
        await agent.RunAsync(BuildTurnPrompt("Paris", 1, 15, scenarioNonce), session);
        await agent.RunAsync(BuildTurnPrompt("Rome", 16, 30), session);
        await agent.RunAsync("Reply in one short sentence without calling any tools: what season is best to visit Oslo?", session);

        output.WriteLine($"=== {label} (calls: {recorder.Calls.Count}) ===");
        this.WriteCallSummary(recorder.Calls);

        // Expect 4 calls: #1 turn 1, #2 turn 2, #3 summarization, #4 turn 3 (with compacted summary).
        Assert.Equal(4, recorder.Calls.Count);
        return (recorder.Calls[2], recorder.Calls);
    }

    private void WriteCallSummary(List<RecordedCall> calls)
    {
        for (int i = 0; i < calls.Count; i++)
        {
            RecordedCall call = calls[i];
            long uncached = call.InputTokens - call.CachedInputTokens;
            double pct = call.InputTokens > 0 ? call.CachedInputTokens * 100.0 / call.InputTokens : 0.0;
            output.WriteLine($"  Call #{i + 1}: messages={call.MessageCount}, tools={call.ToolCount}, input={call.InputTokens}, cached={call.CachedInputTokens} ({pct:F1}%), uncached={uncached}, output={call.OutputTokens}");
        }
    }

    [Description("Gets the forecast weather for a destination city and travel month.")]
    private static string GetWeather(
        [Description("Destination city name.")] string city,
        [Description("Travel month name.")] string month) =>
        $"Mild and pleasant in {city} during {month}.";

    [Description("Gets a destination packing checklist based on climate and trip length.")]
    private static string GetPackingChecklist(
        [Description("Destination city name.")] string city,
        [Description("Number of days for the trip.")] int days) =>
        $"Packing checklist for {days} days in {city}: comfortable walking shoes, light jacket, adapter.";

    private static string BuildLargeUniqueInstructions(string label, string? nonce = null)
    {
        StringBuilder sb = new();
        sb.AppendLine($"Session isolation nonce: {nonce ?? Guid.NewGuid().ToString("N")} ({label}).");
        sb.AppendLine("You are a thorough international travel advisor following an extensive corporate travel handbook.");
        sb.AppendLine("Always keep answers brief and factual when the user asks for a short sentence.");
        sb.AppendLine();

        // ~20 structured policy sections (~1,500+ tokens) so system instructions + tools exceed 1,024 tokens.
        for (int i = 1; i <= 20; i++)
        {
            sb.AppendLine($"## Travel Policy Section {i:D2}: Regional Advisory and Documentation Standards");
            sb.AppendLine($"Rule {i:D2}.1: Verify passport validity extends at least six months past the scheduled return date for itinerary code TRV-{i:D3}.");
            sb.AppendLine($"Rule {i:D2}.2: Confirm local rail pass reservations, regional transit cards, museum timed-entry tickets, and seasonal weather gear guidance.");
            sb.AppendLine($"Rule {i:D2}.3: Document dietary notes, emergency embassy contacts, power plug voltage requirements, and luggage weight allowances.");
            sb.AppendLine();
        }

        return sb.ToString();
    }

    private static string BuildTurnPrompt(string city, int startDay, int endDay, string? nonce = null)
    {
        StringBuilder sb = new();
        if (nonce is not null)
        {
            sb.AppendLine($"Scenario isolation nonce: {nonce}.");
        }

        sb.AppendLine($"Here are our draft trip notes for {city}. Reply in one short sentence without calling any tools acknowledging the best season to visit {city}.");
        for (int day = startDay; day <= endDay; day++)
        {
            sb.AppendLine($"Day {day:D2} ({city}): Morning walking tour of historic district sector {day:D2}, afternoon museum visit with timed ticket REF-{city.ToUpperInvariant()}-{day:D3}, evening regional dinner reservation near central transit hub, hotel confirmation code HTL-{day:D4}.");
        }

        return sb.ToString();
    }

    private static string FormatCalls(List<RecordedCall> calls) =>
        string.Join(", ", calls.Select((c, i) => $"#{i + 1}(in={c.InputTokens},cached={c.CachedInputTokens})"));

    private sealed class RecordedCall(int messageCount, int toolCount, long inputTokens, long cachedInputTokens, long outputTokens)
    {
        public int MessageCount { get; } = messageCount;

        public int ToolCount { get; } = toolCount;

        public long InputTokens { get; } = inputTokens;

        public long CachedInputTokens { get; } = cachedInputTokens;

        public long OutputTokens { get; } = outputTokens;
    }

    private sealed class UsageRecordingChatClient(IChatClient innerClient) : DelegatingChatClient(innerClient)
    {
        public List<RecordedCall> Calls { get; } = [];

        public override async Task<ChatResponse> GetResponseAsync(
            IEnumerable<ChatMessage> messages,
            ChatOptions? options = null,
            CancellationToken cancellationToken = default)
        {
            List<ChatMessage> materialized = messages as List<ChatMessage> ?? [.. messages];
            ChatResponse response = await base.GetResponseAsync(materialized, options, cancellationToken).ConfigureAwait(false);
            // Snapshot scalar usage counts immediately because FunctionInvokingChatClient mutates
            // the first iteration's UsageDetails instance in place when aggregating multi-iteration totals.
            this.Calls.Add(new RecordedCall(
                materialized.Count,
                options?.Tools?.Count ?? 0,
                response.Usage?.InputTokenCount ?? 0,
                response.Usage?.CachedInputTokenCount ?? 0,
                response.Usage?.OutputTokenCount ?? 0));
            return response;
        }
    }
}
