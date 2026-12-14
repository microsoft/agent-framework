// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.Linq;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Compaction;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.UnitTests.Compaction;

/// <summary>
/// Contains tests for the <see cref="ToolResultReductionCompactionStrategy"/> class.
/// </summary>
public sealed class ToolResultReductionCompactionStrategyTests
{
    [Fact]
    public void ConstructorValidatesArguments()
    {
        // Arrange
        static ValueTask<FunctionResultContent?> ReducerAsync(ToolResultReductionContext context, CancellationToken _) =>
            new(context.CreateReducedResult("short"));

        ToolResultReducer nullReducer = null!;
        IReadOnlyDictionary<string, ToolResultReducer> nullReducers = null!;
        Dictionary<string, ToolResultReducer> reducers = new() { ["search"] = ReducerAsync };
        Dictionary<string, ToolResultReducer> reducersWithNull = new() { ["search"] = null! };

        // Act & Assert
        Assert.Throws<ArgumentNullException>(() => new ToolResultReductionCompactionStrategy(nullReducer, CompactionTriggers.Always));
        Assert.Throws<ArgumentNullException>(() => new ToolResultReductionCompactionStrategy(ReducerAsync, null!));
        Assert.Throws<ArgumentNullException>(() => new ToolResultReductionCompactionStrategy(nullReducers, CompactionTriggers.Always));
        Assert.Throws<ArgumentNullException>(() => new ToolResultReductionCompactionStrategy(reducers, null!));
        Assert.Throws<ArgumentException>(() => new ToolResultReductionCompactionStrategy(reducersWithNull, CompactionTriggers.Always));
        Assert.Throws<ArgumentException>(() => new ToolResultReductionCompactionStrategy(ReducerAsync, CompactionTriggers.Always, 0, null, "   "));
        Assert.Throws<ArgumentException>(() => new ToolResultReductionCompactionStrategy(ReducerAsync, CompactionTriggers.Always, 0, null, "stage\n1"));
        Assert.Throws<ArgumentException>(() => new ToolResultReductionCompactionStrategy(reducers, CompactionTriggers.Always, stageId: "stage\r1"));
    }

    [Fact]
    public async Task CompactAsyncReducesRegisteredToolWhilePreservingCallResultParityAsync()
    {
        // Arrange
        ToolResultReductionContext? capturedContext = null;
        ToolResultReductionCompactionStrategy strategy = new(
            new Dictionary<string, ToolResultReducer>
            {
                ["search_docs"] = (context, _) =>
                {
                    capturedContext = context;
                    return new(context.CreateReducedResult("top-hit"));
                },
            },
            CompactionTriggers.TokensExceed(20));

        ChatMessage user = new(ChatRole.User, "Find architecture docs");
        FunctionCallContent searchCall = new("call-search", "search_docs", new Dictionary<string, object?> { ["query"] = "compaction" });
        FunctionCallContent weatherCall = new("call-weather", "get_weather", new Dictionary<string, object?> { ["city"] = "Seattle" });
        ChatMessage assistantCall = new(ChatRole.Assistant, [searchCall, weatherCall]);

        FunctionResultContent originalSearchResult = new("call-search", new string('A', 400))
        {
            RawRepresentation = new object(),
            Annotations = [new CitationAnnotation { Title = "Doc 1" }],
            AdditionalProperties = new AdditionalPropertiesDictionary { ["source"] = "retrieval" },
        };
        ChatMessage searchResultMsg = new(ChatRole.Tool, [originalSearchResult])
        {
            RawRepresentation = new object(),
        };
        ChatMessage weatherResultMsg = new(ChatRole.Tool, [new FunctionResultContent("call-weather", "Sunny, 72F")]);

        CompactionMessageIndex index = CompactionMessageIndex.Create([user, assistantCall, searchResultMsg, weatherResultMsg]);
        int beforeTokens = index.IncludedTokenCount;
        int beforeMessages = index.IncludedMessageCount;

        // Act
        bool compacted = await strategy.CompactAsync(index);

        // Assert — context exposed tool metadata, call/result structure and CallIds preserved, tokens shrank, RawRepresentation cleared
        Assert.True(compacted);
        Assert.NotNull(capturedContext);
        Assert.Equal("search_docs", capturedContext!.ToolName);
        Assert.Equal("call-search", capturedContext.CallId);
        Assert.Same(searchCall, capturedContext.FunctionCall);
        Assert.Equal("compaction", capturedContext.FunctionCall.Arguments?["query"]);
        Assert.Same(originalSearchResult, capturedContext.FunctionResult);
        Assert.Same(index, capturedContext.Index);

        Assert.Equal(beforeMessages, index.IncludedMessageCount);
        Assert.True(index.IncludedTokenCount < beforeTokens);

        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal(4, included.Count);
        Assert.Equal(ChatRole.User, included[0].Role);
        Assert.Equal(ChatRole.Assistant, included[1].Role);
        Assert.Equal(2, included[1].Contents.Count);
        Assert.Equal("call-search", ((FunctionCallContent)included[1].Contents[0]).CallId);
        Assert.Equal("call-weather", ((FunctionCallContent)included[1].Contents[1]).CallId);

        Assert.Equal(ChatRole.Tool, included[2].Role);
        Assert.Null(included[2].RawRepresentation);
        FunctionResultContent reducedSearchResult = Assert.IsType<FunctionResultContent>(Assert.Single(included[2].Contents));
        Assert.Equal("call-search", reducedSearchResult.CallId);
        Assert.Equal("top-hit", reducedSearchResult.Result);
        Assert.Null(reducedSearchResult.RawRepresentation);
        Assert.NotNull(reducedSearchResult.Annotations);
        Assert.Single(reducedSearchResult.Annotations);
        Assert.Equal("retrieval", reducedSearchResult.AdditionalProperties?["source"]);

        // Unregistered tool result preserved intact
        Assert.Equal(ChatRole.Tool, included[3].Role);
        FunctionResultContent preservedWeatherResult = Assert.IsType<FunctionResultContent>(Assert.Single(included[3].Contents));
        Assert.Equal("call-weather", preservedWeatherResult.CallId);
        Assert.Equal("Sunny, 72F", preservedWeatherResult.Result);

        // Original input objects were not mutated
        Assert.Equal(new string('A', 400), originalSearchResult.Result);
        Assert.NotNull(originalSearchResult.RawRepresentation);
        Assert.NotNull(searchResultMsg.RawRepresentation);
    }

    [Fact]
    public async Task CompactAsyncNullReturnLeavesOriginalUnchangedWhileCreateReducedResultNullReplacesAsync()
    {
        // Arrange — reducer returning null leaves the group untouched
        ToolResultReductionCompactionStrategy noopStrategy = new(
            (_, _) => new ValueTask<FunctionResultContent?>((FunctionResultContent?)null),
            CompactionTriggers.Always);

        CompactionMessageIndex noopIndex = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Run tool"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "my_tool")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", "original-payload")]),
        ]);

        // Act
        bool noopCompacted = await noopStrategy.CompactAsync(noopIndex);

        // Assert
        Assert.False(noopCompacted);
        Assert.Equal(2, noopIndex.Groups.Count);
        Assert.False(noopIndex.Groups[1].IsExcluded);

        // Arrange — reducer calling CreateReducedResult(null) explicitly replaces payload with null
        ToolResultReductionCompactionStrategy nullPayloadStrategy = new(
            (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult(null)),
            CompactionTriggers.Always);

        CompactionMessageIndex nullIndex = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Run tool"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "my_tool")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", "original-payload")]),
        ]);

        // Act
        bool nullCompacted = await nullPayloadStrategy.CompactAsync(nullIndex);

        // Assert
        Assert.True(nullCompacted);
        List<ChatMessage> included = [.. nullIndex.GetIncludedMessages()];
        FunctionResultContent replaced = Assert.IsType<FunctionResultContent>(Assert.Single(included[2].Contents));
        Assert.Equal("c1", replaced.CallId);
        Assert.Null(replaced.Result);
    }

    [Fact]
    public async Task CompactAsyncMismatchedCallIdThrowsAsync()
    {
        // Arrange — faulty reducer returns a FunctionResultContent with a different CallId
        ToolResultReductionCompactionStrategy strategy = new(
            (_, _) => new ValueTask<FunctionResultContent?>(new FunctionResultContent("wrong-call-id", "short")),
            CompactionTriggers.Always);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Run tool"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "my_tool")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", "original")]),
        ]);

        // Act & Assert
        await Assert.ThrowsAsync<InvalidOperationException>(() => strategy.CompactAsync(index).AsTask());
    }

    [Fact]
    public async Task CompactAsyncSingleReducerAppliesToAllToolsAsync()
    {
        // Arrange
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult($"{context.ToolName}:trimmed")),
            CompactionTriggers.Always);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Run tools"),
            new ChatMessage(ChatRole.Assistant,
            [
                new FunctionCallContent("c1", "tool_a"),
                new FunctionCallContent("c2", "tool_b"),
            ]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", new string('a', 200))]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c2", new string('b', 200))]),
        ]);

        // Act
        bool compacted = await strategy.CompactAsync(index);

        // Assert
        Assert.True(compacted);
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal("tool_a:trimmed", ((FunctionResultContent)included[2].Contents[0]).Result);
        Assert.Equal("tool_b:trimmed", ((FunctionResultContent)included[3].Contents[0]).Result);
    }

    [Fact]
    public async Task CompactAsyncGetResultAsStringHandlesJsonElementShapesAsync()
    {
        // Arrange — exercises JsonElement shapes produced by AIFunctionFactory (#9918)
        List<string?> observedStrings = [];
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) =>
            {
                string? text = context.GetResultAsString();
                observedStrings.Add(text);
                return new ValueTask<FunctionResultContent?>(context.CreateReducedResult(text is null ? "was-null" : $"len:{text.Length}"));
            },
            CompactionTriggers.Always);

        const string ObjJson = "{\"chunks\":[{\"score\":0.9,\"text\":\"alpha\"}]}";
        using JsonDocument strDoc = JsonDocument.Parse("\"plain string value\"");
        using JsonDocument objDoc = JsonDocument.Parse(ObjJson);
        using JsonDocument nullDoc = JsonDocument.Parse("null");

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Query"),
            new ChatMessage(ChatRole.Assistant,
            [
                new FunctionCallContent("c1", "str_tool"),
                new FunctionCallContent("c2", "obj_tool"),
                new FunctionCallContent("c3", "null_tool"),
            ]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", strDoc.RootElement.Clone())]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c2", objDoc.RootElement.Clone())]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c3", nullDoc.RootElement.Clone())]),
        ]);

        // Act
        bool compacted = await strategy.CompactAsync(index);

        // Assert
        Assert.True(compacted);
        Assert.Equal(["plain string value", ObjJson, null], observedStrings);
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal($"len:{"plain string value".Length}", ((FunctionResultContent)included[2].Contents[0]).Result);
        Assert.Equal($"len:{ObjJson.Length}", ((FunctionResultContent)included[3].Contents[0]).Result);
        Assert.Equal("was-null", ((FunctionResultContent)included[4].Contents[0]).Result);
    }

    [Fact]
    public async Task CompactAsyncIdenticalJsonElementResultIsTreatedAsNoOpAsync()
    {
        // Arrange — reducer returns a newly parsed JsonElement with identical JSON content
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) =>
            {
                using JsonDocument copy = JsonDocument.Parse(context.GetResultAsString()!);
                return new ValueTask<FunctionResultContent?>(context.CreateReducedResult(copy.RootElement.Clone()));
            },
            CompactionTriggers.Always);

        using JsonDocument original = JsonDocument.Parse("{\"hits\":1}");
        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Query"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", original.RootElement.Clone())]),
        ]);

        // Act
        bool compacted = await strategy.CompactAsync(index);

        // Assert — no redundant replacement group created
        Assert.False(compacted);
        Assert.Equal(2, index.Groups.Count);
        Assert.False(index.Groups[1].IsExcluded);
    }

    [Fact]
    public async Task CompactAsyncPreservesReasoningMessagesInsideToolCallGroupAsync()
    {
        // Arrange — reasoning-only assistant messages before and after tool call/result
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult("compact")),
            CompactionTriggers.Always);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Analyze"),
            new ChatMessage(ChatRole.Assistant, [new TextReasoningContent("Thinking before call") { ProtectedData = "sig-1" }]),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", new string('R', 300))]),
            new ChatMessage(ChatRole.Assistant, [new TextReasoningContent("Thinking after result") { ProtectedData = "sig-2" }]),
        ]);

        // Act
        bool compacted = await strategy.CompactAsync(index);

        // Assert — exact message ordering and reasoning ProtectedData preserved
        Assert.True(compacted);
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal(5, included.Count);
        TextReasoningContent reasoningBefore = Assert.IsType<TextReasoningContent>(Assert.Single(included[1].Contents));
        Assert.Equal("Thinking before call", reasoningBefore.Text);
        Assert.Equal("sig-1", reasoningBefore.ProtectedData);
        Assert.Equal("c1", Assert.IsType<FunctionCallContent>(Assert.Single(included[2].Contents)).CallId);
        Assert.Equal("compact", Assert.IsType<FunctionResultContent>(Assert.Single(included[3].Contents)).Result);
        TextReasoningContent reasoningAfter = Assert.IsType<TextReasoningContent>(Assert.Single(included[4].Contents));
        Assert.Equal("Thinking after result", reasoningAfter.Text);
        Assert.Equal("sig-2", reasoningAfter.ProtectedData);
    }

    [Fact]
    public async Task CompactAsyncReducesOldestFirstAndStopsWhenTargetMetAsync()
    {
        // Arrange — two oversized tool results; reducing only the oldest brings tokens under 120
        List<string> reducedCallIds = [];
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) =>
            {
                reducedCallIds.Add(context.CallId);
                return new ValueTask<FunctionResultContent?>(context.CreateReducedResult("ok"));
            },
            CompactionTriggers.TokensExceed(120));

        string payload = new('Z', 400); // ~100 tokens each
        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", payload)]),
            new ChatMessage(ChatRole.User, "Q2"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c2", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c2", payload)]),
        ]);

        // Act
        bool compacted = await strategy.CompactAsync(index);

        // Assert — oldest reduced, newest retained at full fidelity because target was satisfied
        Assert.True(compacted);
        Assert.Equal(["c1"], reducedCallIds);
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal("ok", ((FunctionResultContent)included[2].Contents[0]).Result);
        Assert.Equal(payload, ((FunctionResultContent)included[5].Contents[0]).Result);
    }

    [Fact]
    public async Task CompactAsyncRespectsMinimumPreservedGroupsAsync()
    {
        // Arrange — protect the last 2 non-system groups (latest ToolCall + latest User)
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult("short")),
            CompactionTriggers.Always,
            minimumPreservedGroups: 2,
            target: null);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", "old-big-payload")]),
            new ChatMessage(ChatRole.User, "Q2"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c2", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c2", "recent-big-payload")]),
        ]);

        // Act
        bool compacted = await strategy.CompactAsync(index);

        // Assert — only oldest tool group reduced; recent tool group protected
        Assert.True(compacted);
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal("short", ((FunctionResultContent)included[2].Contents[0]).Result);
        Assert.Equal("recent-big-payload", ((FunctionResultContent)included[5].Contents[0]).Result);
    }

    [Fact]
    public async Task CompactAsyncDoesNotReReduceOwnOutputOnSubsequentPassAsync()
    {
        // Arrange — non-idempotent counter-based reducer to prove same strategy skips its own output
        int invocationCount = 0;
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult($"pass-{++invocationCount}")),
            CompactionTriggers.Always);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Query"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", "initial")]),
        ]);

        // Act
        bool firstPass = await strategy.CompactAsync(index);
        bool secondPass = await strategy.CompactAsync(index);

        // Assert
        Assert.True(firstPass);
        Assert.False(secondPass);
        Assert.Equal(1, invocationCount);
    }

    [Fact]
    public async Task CompactAsyncComposesInMultiStageReductionAndToolResultCompactionPipelineAsync()
    {
        // Arrange — Stage 1 shrinks 5 chunks -> 3 chunks, Stage 2 shrinks 3 chunks -> 1 chunk,
        // Stage 3 (ToolResultCompactionStrategy) collapses older groups into Summary when triggered.
        static FunctionResultContent KeepTopChunks(ToolResultReductionContext context, int maxChunks)
        {
            string[] lines = (context.GetResultAsString() ?? string.Empty).Split('\n');
            return context.CreateReducedResult(string.Join("\n", lines.Take(maxChunks)));
        }

        ToolResultReductionCompactionStrategy stage1 = new(
            (ctx, _) => new ValueTask<FunctionResultContent?>(KeepTopChunks(ctx, 3)),
            CompactionTriggers.TokensExceed(30));

        ToolResultReductionCompactionStrategy stage2 = new(
            (ctx, _) => new ValueTask<FunctionResultContent?>(KeepTopChunks(ctx, 1)),
            CompactionTriggers.TokensExceed(15));

        ToolResultCompactionStrategy stage3 = new(
            CompactionTriggers.TokensExceed(100), // Does not fire yet while reduced payload is small
            minimumPreservedGroups: 1);

        PipelineCompactionStrategy pipeline = new(stage1, stage2, stage3);

        string fiveChunks = string.Join("\n", Enumerable.Range(1, 5).Select(i => $"chunk-{i}: " + new string('x', 40)));
        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Search"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "retrieve")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", fiveChunks)]),
        ]);

        // Act — Stage 1 and Stage 2 both run sequentially while preserving ToolCall structure
        bool compacted = await pipeline.CompactAsync(index);

        // Assert — Stage 2 reduced Stage 1's output down to 1 chunk while keeping ToolCall group intact
        Assert.True(compacted);
        Assert.True(CompactionTriggers.HasToolCalls()(index));
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal(3, included.Count);
        Assert.Equal("chunk-1: " + new string('x', 40), ((FunctionResultContent)included[2].Contents[0]).Result);

        // Act — later, ToolResultCompactionStrategy collapses the already-reduced ToolCall group into Summary
        ToolResultCompactionStrategy collapseOld = new(CompactionTriggers.Always, minimumPreservedGroups: 0);
        bool collapsed = await collapseOld.CompactAsync(index);

        // Assert — collapsed summary contains the reduced 1-chunk result
        Assert.True(collapsed);
        Assert.False(CompactionTriggers.HasToolCalls()(index));
        List<ChatMessage> afterCollapse = [.. index.GetIncludedMessages()];
        Assert.Equal(2, afterCollapse.Count);
        Assert.Contains("chunk-1:", afterCollapse[1].Text);
        Assert.DoesNotContain("chunk-2:", afterCollapse[1].Text);
    }

    [Fact]
    public async Task CompactAsyncPreservesDictionaryComparerAppliesFallbackAndPropagatesCancellationAsync()
    {
        // Arrange — case-insensitive dictionary + fallback reducer + async CancellationToken check
        using CancellationTokenSource cts = new();
        CancellationToken observedToken = default;

        Dictionary<string, ToolResultReducer> reducers = new(StringComparer.OrdinalIgnoreCase)
        {
            ["search_docs"] = async (context, cancellationToken) =>
            {
                observedToken = cancellationToken;
                await Task.Yield();
                cancellationToken.ThrowIfCancellationRequested();
                return context.CreateReducedResult("matched-case-insensitive");
            },
        };

        ToolResultReductionCompactionStrategy strategy = new(
            reducers,
            CompactionTriggers.Always,
            defaultReducer: (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult($"fallback:{context.ToolName}")));

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Run"),
            new ChatMessage(ChatRole.Assistant,
            [
                new FunctionCallContent("c1", "SEARCH_DOCS"),
                new FunctionCallContent("c2", "other_tool"),
            ]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", "large-1")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c2", "large-2")]),
        ]);

        // Act
        bool compacted = await strategy.CompactAsync(index, cancellationToken: cts.Token);

        // Assert
        Assert.True(compacted);
        Assert.Equal(cts.Token, observedToken);
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal("matched-case-insensitive", ((FunctionResultContent)included[2].Contents[0]).Result);
        Assert.Equal("fallback:other_tool", ((FunctionResultContent)included[3].Contents[0]).Result);

        // Arrange — empty dictionary with no fallback returns false cleanly
        ToolResultReductionCompactionStrategy emptyStrategy = new(
            new Dictionary<string, ToolResultReducer>(),
            CompactionTriggers.Always);

        Assert.False(await emptyStrategy.CompactAsync(index));
    }

    [Fact]
    public async Task ChatClientAgentWithBuilderCompactionProviderReducesToolResultPreservingParityAndFullHistoryAsync()
    {
        // Arrange — real AIFunctionFactory tool returning 10 ranked chunks (marshaled as JsonElement)
        static string SearchDocs(string query)
        {
            string[] chunks = [.. Enumerable.Range(1, 10).Select(i => $"{{\"id\":{i},\"score\":{(11 - i) / 10.0:F1},\"text\":\"{query} chunk {i} {new string('D', 80)}\"}}")];
            return "[" + string.Join(",", chunks) + "]";
        }

        int reducerCallCount = 0;
        ToolResultReductionCompactionStrategy reductionStrategy = new(
            new Dictionary<string, ToolResultReducer>
            {
                ["SearchDocs"] = (context, _) =>
                {
                    reducerCallCount++;
                    string? raw = context.GetResultAsString();
                    if (string.IsNullOrEmpty(raw))
                    {
                        return new ValueTask<FunctionResultContent?>((FunctionResultContent?)null);
                    }

                    using JsonDocument doc = JsonDocument.Parse(raw);
                    if (doc.RootElement.ValueKind != JsonValueKind.Array || doc.RootElement.GetArrayLength() <= 2)
                    {
                        return new ValueTask<FunctionResultContent?>((FunctionResultContent?)null);
                    }

                    string topTwo = "[" + string.Join(",", doc.RootElement.EnumerateArray().Take(2).Select(e => e.GetRawText())) + "]";
                    return new ValueTask<FunctionResultContent?>(context.CreateReducedResult(topTwo));
                },
            },
            CompactionTriggers.TokensExceed(100));

        PipelineCompactionStrategy pipeline = new(
            reductionStrategy,
            new ToolResultCompactionStrategy(CompactionTriggers.TokensExceed(5000), minimumPreservedGroups: 2));

        List<List<ChatMessage>> observedRequests = [];
        int callNumber = 0;
        ScriptedChatClient scriptedClient = new(messages =>
        {
            observedRequests.Add([.. messages.Select(m => m.Clone())]);
            return ++callNumber switch
            {
                1 => new ChatResponse(new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call-1", "SearchDocs", new Dictionary<string, object?> { ["query"] = "compaction" })])),
                2 => new ChatResponse(new ChatMessage(ChatRole.Assistant, "Based on the top chunks, compaction preserves parity.")),
                _ => new ChatResponse(new ChatMessage(ChatRole.Assistant, "Follow-up answered.")),
            };
        });

        AIAgent agent = scriptedClient
            .AsBuilder()
            .UseAIContextProviders(new CompactionProvider(pipeline))
            .BuildAIAgent(new ChatClientAgentOptions
            {
                Name = "DocAgent",
                ChatOptions = new ChatOptions
                {
                    Tools = [AIFunctionFactory.Create(SearchDocs, nameof(SearchDocs))],
                },
            });

        AgentSession session = await agent.CreateSessionAsync();

        // Act — Turn 1 triggers tool call + reduction; Turn 2 verifies incremental update without re-reducing
        await agent.RunAsync("Explain compaction", session);
        await agent.RunAsync("Any extra details?", session);

        // Assert — 3 model calls: Turn 1 initial, Turn 1 post-tool, Turn 2 follow-up
        Assert.Equal(3, observedRequests.Count);
        Assert.Equal(1, reducerCallCount);

        // Call 2 (in-loop after tool execution): assistant call + tool result parity intact, reduced to 2 chunks
        List<ChatMessage> postToolRequest = observedRequests[1];
        ChatMessage sentCallMsg = Assert.Single(postToolRequest, m => m.Role == ChatRole.Assistant && m.Contents.OfType<FunctionCallContent>().Any());
        ChatMessage sentResultMsg = Assert.Single(postToolRequest, m => m.Role == ChatRole.Tool);
        FunctionCallContent sentCall = Assert.Single(sentCallMsg.Contents.OfType<FunctionCallContent>());
        FunctionResultContent sentResult = Assert.Single(sentResultMsg.Contents.OfType<FunctionResultContent>());
        Assert.Equal("call-1", sentCall.CallId);
        Assert.Equal("call-1", sentResult.CallId);
        using (JsonDocument sentDoc = JsonDocument.Parse(sentResult.Result!.ToString()!))
        {
            Assert.Equal(2, sentDoc.RootElement.GetArrayLength());
        }

        // Call 3 (Turn 2): Turn 1's reduced call/result pair is still intact without re-running the reducer
        List<ChatMessage> turn2Request = observedRequests[2];
        ChatMessage turn2ResultMsg = Assert.Single(turn2Request, m => m.Role == ChatRole.Tool);
        FunctionResultContent turn2Result = Assert.Single(turn2ResultMsg.Contents.OfType<FunctionResultContent>());
        Assert.Equal("call-1", turn2Result.CallId);
        using (JsonDocument turn2Doc = JsonDocument.Parse(turn2Result.Result!.ToString()!))
        {
            Assert.Equal(2, turn2Doc.RootElement.GetArrayLength());
        }

        // Stored chat history retains all 6 original messages (including opening user prompt and full 10-chunk tool result)
        Assert.True(session.TryGetInMemoryChatHistory(out List<ChatMessage>? history));
        Assert.NotNull(history);
        Assert.Equal(6, history!.Count);
        Assert.Equal("Explain compaction", history[0].Text);
        ChatMessage storedToolMsg = Assert.Single(history, m => m.Role == ChatRole.Tool);
        FunctionResultContent storedResult = Assert.Single(storedToolMsg.Contents.OfType<FunctionResultContent>());
        string storedJson = storedResult.Result is JsonElement je && je.ValueKind == JsonValueKind.String
            ? je.GetString()!
            : storedResult.Result!.ToString()!;
        using JsonDocument storedDoc = JsonDocument.Parse(storedJson);
        Assert.Equal(10, storedDoc.RootElement.GetArrayLength());
    }

    [Fact]
    public async Task CompactionProviderWithToolResultReductionDoesNotReRunNonIdempotentReducerAcrossSessionSerializationAsync()
    {
        // Arrange — non-idempotent counter reducer + null MessageId + JsonElement payload across JSON round-trip
        int invocationCount = 0;
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult($"pass-{++invocationCount}")),
            CompactionTriggers.Always);

        CompactionProvider provider = new(strategy);
        Mock<AIAgent> mockAgent = new() { CallBase = true };
        ChatClientAgentSession session = new();

        const string RawJson = "{\"items\":[\"alpha\",\"beta\",\"gamma\"]}";
        using JsonDocument doc1 = JsonDocument.Parse(RawJson);
        using JsonDocument doc2 = JsonDocument.Parse(RawJson);

        List<ChatMessage> turn1Messages =
        [
            new ChatMessage(ChatRole.User, "Search"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", doc1.RootElement.Clone())]),
        ];

        await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext { Messages = turn1Messages }));
        Assert.Equal(1, invocationCount);

        // Act — serialize and restore session, then invoke Turn 2 with independently parsed JsonElement (null MessageId)
        JsonElement serialized = session.Serialize();
        ChatClientAgentSession restoredSession = ChatClientAgentSession.Deserialize(serialized);

        List<ChatMessage> turn2Messages =
        [
            new ChatMessage(ChatRole.User, "Search"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", doc2.RootElement.Clone())]),
            new ChatMessage(ChatRole.Assistant, "Answer."),
            new ChatMessage(ChatRole.User, "Follow-up"),
        ];

        AIContext turn2Result = await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            restoredSession,
            new AIContext { Messages = turn2Messages }));

        // Assert — persistent stage marker prevented re-reduction after session round-trip
        Assert.Equal(1, invocationCount);
        List<ChatMessage> resultList = [.. turn2Result.Messages!];
        Assert.Equal("pass-1", ((FunctionResultContent)resultList[2].Contents[0]).Result?.ToString());
    }

    [Fact]
    public async Task PipelineMultiStageJsonThenPlainTextDoesNotReRunStage1OnSubsequentPassAsync()
    {
        // Arrange — Stage 1 parses JSON (throws on non-JSON); Stage 2 converts JSON to plain text
        int stage1Calls = 0;
        int stage2Calls = 0;

        ToolResultReductionCompactionStrategy jsonStage = new(
            (context, _) =>
            {
                stage1Calls++;
                using JsonDocument doc = JsonDocument.Parse(context.GetResultAsString()!);
                string firstItem = doc.RootElement[0].GetRawText();
                return new ValueTask<FunctionResultContent?>(context.CreateReducedResult($"[{firstItem}]"));
            },
            CompactionTriggers.Always);

        ToolResultReductionCompactionStrategy plainTextStage = new(
            (context, _) =>
            {
                stage2Calls++;
                return new ValueTask<FunctionResultContent?>(context.CreateReducedResult("plain text summary"));
            },
            CompactionTriggers.Always);

        PipelineCompactionStrategy pipeline = new(jsonStage, plainTextStage);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Search"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", "[{\"id\":1},{\"id\":2}]")]),
        ]);

        // Act — Pass 1 runs Stage 1 then Stage 2; Pass 2 must carry Stage 1's marker and skip both
        bool pass1 = await pipeline.CompactAsync(index);
        bool pass2 = await pipeline.CompactAsync(index);

        // Assert
        Assert.True(pass1);
        Assert.False(pass2);
        Assert.Equal(1, stage1Calls);
        Assert.Equal(1, stage2Calls);
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal("plain text summary", ((FunctionResultContent)included[2].Contents[0]).Result);
    }

    [Fact]
    public async Task CompactAsyncDirectFunctionResultReturnClearsRawRepresentationAsync()
    {
        // Arrange — reducer constructs FunctionResultContent directly and copies RawRepresentation
        object rawProviderItem = new();
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) => new ValueTask<FunctionResultContent?>(new FunctionResultContent(context.CallId, "reduced")
            {
                RawRepresentation = context.FunctionResult.RawRepresentation,
            }),
            CompactionTriggers.Always);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Run"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", "original-large") { RawRepresentation = rawProviderItem }]),
        ]);

        // Act
        bool compacted = await strategy.CompactAsync(index);

        // Assert — strategy normalized the replacement and cleared RawRepresentation
        Assert.True(compacted);
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        FunctionResultContent reduced = Assert.IsType<FunctionResultContent>(Assert.Single(included[2].Contents));
        Assert.Equal("reduced", reduced.Result);
        Assert.Null(reduced.RawRepresentation);
    }

    [Fact]
    public async Task CompactAsyncParallelToolResultsStopsMidGroupOnceTargetMetAndReducesRemainingLaterAsync()
    {
        // Arrange — one ToolCall group with two parallel oversized results (~100 tokens each)
        List<string> reducedCallIds = [];
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) =>
            {
                reducedCallIds.Add(context.CallId);
                return new ValueTask<FunctionResultContent?>(context.CreateReducedResult("ok"));
            },
            CompactionTriggers.TokensExceed(120));

        string payload1 = new('X', 400);
        string payload2 = new('Y', 400);
        List<ChatMessage> messages =
        [
            new ChatMessage(ChatRole.User, "Run both"),
            new ChatMessage(ChatRole.Assistant,
            [
                new FunctionCallContent("c1", "search"),
                new FunctionCallContent("c2", "search"),
            ]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", payload1)]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c2", payload2)]),
        ];
        CompactionMessageIndex index = CompactionMessageIndex.Create(messages);

        // Act — Pass 1: shrinking c1 alone brings tokens below 120, so c2 must not be reduced
        bool pass1 = await strategy.CompactAsync(index);

        // Assert — Pass 1 reduced only c1 and preserved c2 at full fidelity
        Assert.True(pass1);
        Assert.Equal(["c1"], reducedCallIds);
        List<ChatMessage> afterPass1 = [.. index.GetIncludedMessages()];
        Assert.Equal("ok", ((FunctionResultContent)afterPass1[2].Contents[0]).Result);
        Assert.Equal(payload2, ((FunctionResultContent)afterPass1[3].Contents[0]).Result);

        // Act — Pass 2: add another message pushing tokens over 120 again; c1 is skipped and c2 is now reduced
        messages.Add(new ChatMessage(ChatRole.User, new string('U', 200)));
        index.Update(messages);
        bool pass2 = await strategy.CompactAsync(index);

        // Assert — Pass 2 skipped c1 and reduced c2
        Assert.True(pass2);
        Assert.Equal(["c1", "c2"], reducedCallIds);
        List<ChatMessage> afterPass2 = [.. index.GetIncludedMessages()];
        Assert.Equal("ok", ((FunctionResultContent)afterPass2[2].Contents[0]).Result);
        Assert.Equal("ok", ((FunctionResultContent)afterPass2[3].Contents[0]).Result);
    }

    [Fact]
    public async Task PipelineFactoryCreatedStagesWithExplicitStageIdsDoNotCollideAsync()
    {
        // Arrange — factory produces two strategy instances sharing the exact same closure method with different captured limits
        List<int> appliedLimits = [];
        ToolResultReductionCompactionStrategy CreateStage(int maxChars, string stageId) =>
            new(
                (context, _) =>
                {
                    appliedLimits.Add(maxChars);
                    string text = context.GetResultAsString() ?? string.Empty;
                    return new ValueTask<FunctionResultContent?>(
                        text.Length <= maxChars ? null : context.CreateReducedResult(text[..maxChars]));
                },
                CompactionTriggers.Always,
                minimumPreservedGroups: 0,
                target: null,
                stageId: stageId);

        ToolResultReductionCompactionStrategy stage1 = CreateStage(maxChars: 20, stageId: "soft-limit");
        ToolResultReductionCompactionStrategy stage2 = CreateStage(maxChars: 8, stageId: "tight-limit");
        Assert.Equal("soft-limit", stage1.StageId);
        Assert.Equal("tight-limit", stage2.StageId);

        PipelineCompactionStrategy pipeline = new(stage1, stage2);
        CompactionProvider provider = new(pipeline);
        Mock<AIAgent> mockAgent = new() { CallBase = true };
        ChatClientAgentSession session = new();

        List<ChatMessage> turn1Messages =
        [
            new ChatMessage(ChatRole.User, "Search"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ")]),
        ];

        // Act — Turn 1 runs both factory-created stages; after session round-trip, Turn 2 skips both
        AIContext turn1Result = await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext { Messages = turn1Messages }));

        JsonElement serialized = session.Serialize();
        ChatClientAgentSession restoredSession = ChatClientAgentSession.Deserialize(serialized);

        AIContext turn2Result = await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            restoredSession,
            new AIContext
            {
                Messages =
                [
                    .. turn1Messages,
                    new ChatMessage(ChatRole.Assistant, "Done."),
                    new ChatMessage(ChatRole.User, "Next"),
                ],
            }));

        // Assert — both stages ran once on Turn 1, and neither re-ran after deserialization on Turn 2
        Assert.Equal([20, 8], appliedLimits);
        Assert.Equal("01234567", ((FunctionResultContent)turn1Result.Messages!.ElementAt(2).Contents[0]).Result);
        Assert.Equal("01234567", ((FunctionResultContent)turn2Result.Messages!.ElementAt(2).Contents[0]).Result?.ToString());
    }

    [Fact]
    public async Task CompactionProviderWithFormattedJsonElementDoesNotRebuildAfterSessionRoundTripAsync()
    {
        // Arrange — pretty-printed JSON payload on Turn 1 (null MessageId); session serialization rewrites it compact
        int reducerCalls = 0;
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult($"reduced-{++reducerCalls}")),
            CompactionTriggers.Always);
        CompactionProvider provider = new(strategy);
        Mock<AIAgent> mockAgent = new() { CallBase = true };
        ChatClientAgentSession session = new();

        const string PrettyJson = "{\n  \"hits\": 1,\n  \"items\": [ \"a\", \"b\" ]\n}";
        using JsonDocument prettyDoc1 = JsonDocument.Parse(PrettyJson);
        using JsonDocument prettyDoc2 = JsonDocument.Parse(PrettyJson);

        await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext
            {
                Messages =
                [
                    new ChatMessage(ChatRole.User, "Search"),
                    new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
                    new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", prettyDoc1.RootElement.Clone())]),
                ],
            }));

        // Act — serialize/deserialize session (which compacts JSON whitespace) and supply pretty JSON again on Turn 2
        JsonElement serialized = session.Serialize();
        ChatClientAgentSession restoredSession = ChatClientAgentSession.Deserialize(serialized);

        AIContext turn2Result = await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            restoredSession,
            new AIContext
            {
                Messages =
                [
                    new ChatMessage(ChatRole.User, "Search"),
                    new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
                    new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", prettyDoc2.RootElement.Clone())]),
                    new ChatMessage(ChatRole.Assistant, "Answer."),
                    new ChatMessage(ChatRole.User, "Follow-up"),
                ],
            }));

        // Assert — cursor matched structurally despite formatting rewrite; reducer did not re-run
        Assert.Equal(1, reducerCalls);
        Assert.Equal("reduced-1", ((FunctionResultContent)turn2Result.Messages!.ElementAt(2).Contents[0]).Result?.ToString());
    }

    [Fact]
    public async Task CompactAsyncSingleToolCallGroupWorksDirectlyAndInsidePipelineAsync()
    {
        // Arrange — standalone single non-system ToolCall group (no preceding User group)
        ToolResultReductionCompactionStrategy reductionStrategy = new(
            (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult("trimmed")),
            CompactionTriggers.Always);

        CompactionMessageIndex directIndex = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.System, "System"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", new string('X', 300))]),
        ]);

        // Act — direct invocation reduces the single ToolCall group
        bool directCompacted = await reductionStrategy.CompactAsync(directIndex);

        // Assert
        Assert.True(directCompacted);
        List<ChatMessage> directIncluded = [.. directIndex.GetIncludedMessages()];
        Assert.Equal(3, directIncluded.Count);
        Assert.Equal("trimmed", ((FunctionResultContent)directIncluded[2].Contents[0]).Result);

        // Arrange — inside PipelineCompactionStrategy alongside ToolResultCompactionStrategy (which keeps its >=2 safeguard)
        PipelineCompactionStrategy pipeline = new(
            new ToolResultReductionCompactionStrategy(
                (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult("pipeline-trimmed")),
                CompactionTriggers.Always),
            new ToolResultCompactionStrategy(CompactionTriggers.Always, minimumPreservedGroups: 0));

        CompactionMessageIndex pipelineIndex = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", new string('Y', 300))]),
        ]);

        // Act
        bool pipelineCompacted = await pipeline.CompactAsync(pipelineIndex);

        // Assert — reduction ran, summary collapse stayed safeguarded on the single group
        Assert.True(pipelineCompacted);
        Assert.True(CompactionTriggers.HasToolCalls()(pipelineIndex));
        List<ChatMessage> pipelineIncluded = [.. pipelineIndex.GetIncludedMessages()];
        Assert.Equal(2, pipelineIncluded.Count);
        Assert.Equal("pipeline-trimmed", ((FunctionResultContent)pipelineIncluded[1].Contents[0]).Result);
    }

    [Fact]
    public async Task PipelineFirstStageNoOpMarkerCarriedForwardWhenDownstreamStageReplacesAsync()
    {
        // Arrange — Stage 1 parses JSON and returns null (no-op) for already-small JSON; Stage 2 converts to plain text
        int stage1Calls = 0;
        int stage2Calls = 0;

        ToolResultReductionCompactionStrategy jsonStage = new(
            (context, _) =>
            {
                stage1Calls++;
                using JsonDocument doc = JsonDocument.Parse(context.GetResultAsString()!);
                if (doc.RootElement.GetArrayLength() <= 2)
                {
                    return new ValueTask<FunctionResultContent?>((FunctionResultContent?)null);
                }

                return new ValueTask<FunctionResultContent?>(context.CreateReducedResult("[]"));
            },
            CompactionTriggers.Always);

        ToolResultReductionCompactionStrategy plainTextStage = new(
            (context, _) =>
            {
                stage2Calls++;
                return new ValueTask<FunctionResultContent?>(context.CreateReducedResult("plain summary text"));
            },
            CompactionTriggers.Always);

        PipelineCompactionStrategy pipeline = new(jsonStage, plainTextStage);

        FunctionResultContent originalResult = new("c1", "[{\"id\":1}]");
        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Search"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [originalResult]),
        ]);

        // Act — Pass 1: Stage 1 returns null, Stage 2 replaces; Pass 2: Stage 1 must NOT run on plain text
        bool pass1 = await pipeline.CompactAsync(index);
        bool pass2 = await pipeline.CompactAsync(index);

        // Assert
        Assert.True(pass1);
        Assert.False(pass2);
        Assert.Equal(1, stage1Calls);
        Assert.Equal(1, stage2Calls);
        Assert.Null(originalResult.AdditionalProperties); // Raw history was never mutated
        Assert.Equal("plain summary text", ((FunctionResultContent)index.GetIncludedMessages().ElementAt(2).Contents[0]).Result);
    }

    [Fact]
    public async Task CompactAsyncReadOnlyDictionaryPreservesCaseInsensitiveComparerAndValidatesNullEntriesAsync()
    {
        // Arrange — case-insensitive Dictionary wrapped in ReadOnlyDictionary
        ReadOnlyDictionary<string, ToolResultReducer> wrappedReducers = new(
            new Dictionary<string, ToolResultReducer>(StringComparer.OrdinalIgnoreCase)
            {
                ["search_docs"] = (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult("matched-readonly")),
            });

        ToolResultReductionCompactionStrategy strategy = new(wrappedReducers, CompactionTriggers.Always);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Query"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "SEARCH_DOCS")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", "large")]),
        ]);

        // Act
        bool compacted = await strategy.CompactAsync(index);

        // Assert — case-insensitive lookup survived ReadOnlyDictionary wrapper
        Assert.True(compacted);
        Assert.Equal("matched-readonly", ((FunctionResultContent)index.GetIncludedMessages().ElementAt(2).Contents[0]).Result);

        // Null entry inside ReadOnlyDictionary still throws ArgumentException
        ReadOnlyDictionary<string, ToolResultReducer> invalidWrapped = new(
            new Dictionary<string, ToolResultReducer> { ["bad"] = null! });
        Assert.Throws<ArgumentException>(() => new ToolResultReductionCompactionStrategy(invalidWrapped, CompactionTriggers.Always));
    }

    [Fact]
    public async Task CompactAsyncGetResultAsStringHandlesClrNullAndNonStringObjectAsync()
    {
        // Arrange
        List<string?> observed = [];
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) =>
            {
                observed.Add(context.GetResultAsString());
                return new ValueTask<FunctionResultContent?>(context.CreateReducedResult("done"));
            },
            CompactionTriggers.Always);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Query"),
            new ChatMessage(ChatRole.Assistant,
            [
                new FunctionCallContent("c1", "null_tool"),
                new FunctionCallContent("c2", "int_tool"),
            ]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", null)]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c2", 12345)]),
        ]);

        // Act
        bool compacted = await strategy.CompactAsync(index);

        // Assert
        Assert.True(compacted);
        Assert.Equal([null, "12345"], observed);
    }

    [Theory]
    [InlineData(1.2345678901234567d)]
    [InlineData(1e30d)]
    public async Task CompactionProviderWithClrDoubleResultPreservesCursorAcrossSessionSerializationAsync(double originalValue)
    {
        // Arrange — ID-less CLR double result exercising precision and out-of-decimal-range round-trip
        int reducerCalls = 0;
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult($"reduced-{++reducerCalls}")),
            CompactionTriggers.Always);
        CompactionProvider provider = new(strategy);
        Mock<AIAgent> mockAgent = new() { CallBase = true };
        ChatClientAgentSession session = new();

        List<ChatMessage> turn1 =
        [
            new ChatMessage(ChatRole.User, "Compute"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "compute")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", originalValue)]),
        ];

        await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext { Messages = turn1 }));

        // Act — serialize/deserialize session and invoke Turn 2 with the live CLR double result
        JsonElement serialized = session.Serialize();
        ChatClientAgentSession restoredSession = ChatClientAgentSession.Deserialize(serialized);

        AIContext turn2Result = await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            restoredSession,
            new AIContext
            {
                Messages =
                [
                    .. turn1,
                    new ChatMessage(ChatRole.Assistant, "Done."),
                    new ChatMessage(ChatRole.User, "Next"),
                ],
            }));

        // Assert — cursor matched the deserialized JsonElement against live CLR double; reducer ran once
        Assert.Equal(1, reducerCalls);
        Assert.Equal("reduced-1", ((FunctionResultContent)turn2Result.Messages!.ElementAt(2).Contents[0]).Result?.ToString());
    }

    [Fact]
    public async Task CompactionProviderWithJsonNullResultPreservesCursorAcrossSessionSerializationAsync()
    {
        // Arrange — ID-less JsonValueKind.Null tool result deserializes as CLR null on round-trip
        int reducerCalls = 0;
        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult($"reduced-{++reducerCalls}")),
            CompactionTriggers.Always);
        CompactionProvider provider = new(strategy);
        Mock<AIAgent> mockAgent = new() { CallBase = true };
        ChatClientAgentSession session = new();

        using JsonDocument nullDoc1 = JsonDocument.Parse("null");
        using JsonDocument nullDoc2 = JsonDocument.Parse("null");

        await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext
            {
                Messages =
                [
                    new ChatMessage(ChatRole.User, "Check"),
                    new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "check")]),
                    new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", nullDoc1.RootElement.Clone())]),
                ],
            }));

        // Act — serialize/deserialize session (JSON null becomes CLR null), then replay Turn 2 with JSON null
        JsonElement serialized = session.Serialize();
        ChatClientAgentSession restoredSession = ChatClientAgentSession.Deserialize(serialized);

        AIContext turn2Result = await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            restoredSession,
            new AIContext
            {
                Messages =
                [
                    new ChatMessage(ChatRole.User, "Check"),
                    new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "check")]),
                    new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", nullDoc2.RootElement.Clone())]),
                    new ChatMessage(ChatRole.Assistant, "Nothing found."),
                    new ChatMessage(ChatRole.User, "Next"),
                ],
            }));

        // Assert — CLR null matched JsonValueKind.Null cursor without rebuilding or re-running reducer
        Assert.Equal(1, reducerCalls);
        Assert.Equal("reduced-1", ((FunctionResultContent)turn2Result.Messages!.ElementAt(2).Contents[0]).Result?.ToString());
    }

    [Fact]
    public async Task CompactionProviderWithClrDictionaryAndListResultsPreservesCursorAcrossSessionSerializationAsync()
    {
        // Arrange — ID-less live CLR Dictionary and List results deserialize as JsonElement on round-trip
        // (using AOT-registered collection types so the test runs with reflection-disabled JSON)
        foreach (object livePayload in new object[]
        {
            new Dictionary<string, object?> { ["hits"] = new List<int> { 1, 2, 3 }, ["ok"] = true, ["empty"] = null },
            new List<int> { 10, 20, 30 },
        })
        {
            int reducerCalls = 0;
            ToolResultReductionCompactionStrategy strategy = new(
                (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult($"reduced-{++reducerCalls}")),
                CompactionTriggers.Always);
            CompactionProvider provider = new(strategy);
            Mock<AIAgent> mockAgent = new() { CallBase = true };
            ChatClientAgentSession session = new();

            List<ChatMessage> turn1 =
            [
                new ChatMessage(ChatRole.User, "Fetch"),
                new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "fetch")]),
                new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", livePayload)]),
            ];

            await provider.InvokingAsync(new AIContextProvider.InvokingContext(
                mockAgent.Object,
                session,
                new AIContext { Messages = turn1 }));

            // Act — round-trip session and invoke Turn 2 with unchanged live CLR payload
            JsonElement serialized = session.Serialize();
            ChatClientAgentSession restoredSession = ChatClientAgentSession.Deserialize(serialized);

            AIContext turn2Result = await provider.InvokingAsync(new AIContextProvider.InvokingContext(
                mockAgent.Object,
                restoredSession,
                new AIContext
                {
                    Messages =
                    [
                        .. turn1,
                        new ChatMessage(ChatRole.Assistant, "Done."),
                        new ChatMessage(ChatRole.User, "Next"),
                    ],
                }));

            // Assert — structural JsonElement-to-CLR match kept cursor intact; reducer ran once
            Assert.Equal(1, reducerCalls);
            Assert.Equal("reduced-1", ((FunctionResultContent)turn2Result.Messages!.ElementAt(2).Contents[0]).Result?.ToString());
        }
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task CompactAsyncSubDecimalTinyJsonNumberReplacedWithZeroIsNotTreatedAsNoOpAsync(bool replaceWithJsonZero)
    {
        // Arrange — JSON 1e-29 rounds to 0m under TryGetDecimal, so replacing with JSON 0 or CLR 0m must NOT be a no-op
        using JsonDocument tinyDoc = JsonDocument.Parse("1e-29");
        using JsonDocument zeroDoc = JsonDocument.Parse("0");

        ToolResultReductionCompactionStrategy strategy = new(
            (context, _) => new ValueTask<FunctionResultContent?>(
                context.CreateReducedResult(replaceWithJsonZero ? zeroDoc.RootElement.Clone() : 0m)),
            CompactionTriggers.Always);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Measure"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "measure")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", tinyDoc.RootElement.Clone())]),
        ]);

        // Act
        bool compacted = await strategy.CompactAsync(index);

        // Assert
        Assert.True(compacted);
        FunctionResultContent reduced = Assert.IsType<FunctionResultContent>(Assert.Single(index.GetIncludedMessages().ElementAt(2).Contents));
        Assert.Equal("0", reduced.Result?.ToString());
    }

    private sealed class ScriptedChatClient(Func<IEnumerable<ChatMessage>, ChatResponse> handler) : IChatClient
    {
        public Task<ChatResponse> GetResponseAsync(IEnumerable<ChatMessage> messages, ChatOptions? options = null, CancellationToken cancellationToken = default)
            => Task.FromResult(handler(messages));

        public IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(IEnumerable<ChatMessage> messages, ChatOptions? options = null, CancellationToken cancellationToken = default)
            => throw new NotImplementedException();

        public object? GetService(Type serviceType, object? serviceKey = null) => null;

        public void Dispose()
        {
        }
    }
}
