// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Net.Http;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Compaction;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.UnitTests.Compaction;

/// <summary>
/// Contains tests for the <see cref="SummarizationCompactionStrategy"/> class.
/// </summary>
public class SummarizationCompactionStrategyTests
{
    /// <summary>
    /// Creates a mock <see cref="IChatClient"/> that returns the specified summary text.
    /// </summary>
    private static IChatClient CreateMockChatClient(string summaryText = "Summary of conversation.")
    {
        Mock<IChatClient> mock = new();
        mock.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(new ChatResponse([new ChatMessage(ChatRole.Assistant, summaryText)]));
        return mock.Object;
    }

    [Fact]
    public async Task CompactAsyncTriggerNotMetReturnsFalseAsync()
    {
        // Arrange — trigger requires > 100000 tokens
        SummarizationCompactionStrategy strategy = new(
            CreateMockChatClient(),
            CompactionTriggers.TokensExceed(100000),
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Hello"),
            new ChatMessage(ChatRole.Assistant, "Hi!"),
        ]);

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert
        Assert.False(result);
        Assert.Equal(2, index.IncludedGroupCount);
    }

    [Fact]
    public async Task CompactAsyncSummarizesOldGroupsAsync()
    {
        // Arrange — always trigger, preserve 1 recent group
        SummarizationCompactionStrategy strategy = new(
            CreateMockChatClient("Key facts from earlier."),
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "First question"),
            new ChatMessage(ChatRole.Assistant, "First answer"),
            new ChatMessage(ChatRole.User, "Second question"),
        ]);

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert
        Assert.True(result);

        List<ChatMessage> included = [.. index.GetIncludedMessages()];

        // Should have: summary + preserved recent group (Second question)
        Assert.Equal(2, included.Count);
        Assert.Contains("[Summary]", included[0].Text);
        Assert.Contains("Key facts from earlier.", included[0].Text);
        Assert.Equal("Second question", included[1].Text);
    }

    [Fact]
    public async Task CompactAsyncPreservesSystemMessagesAsync()
    {
        // Arrange
        SummarizationCompactionStrategy strategy = new(
            CreateMockChatClient(),
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.System, "You are helpful."),
            new ChatMessage(ChatRole.User, "Old question"),
            new ChatMessage(ChatRole.Assistant, "Old answer"),
            new ChatMessage(ChatRole.User, "Recent question"),
        ]);

        // Act
        await strategy.CompactAsync(index);

        // Assert
        List<ChatMessage> included = [.. index.GetIncludedMessages()];

        Assert.Equal("You are helpful.", included[0].Text);
        Assert.Equal(ChatRole.System, included[0].Role);
    }

    [Fact]
    public async Task CompactAsyncInsertsSummaryGroupAtCorrectPositionAsync()
    {
        // Arrange
        SummarizationCompactionStrategy strategy = new(
            CreateMockChatClient("Summary text."),
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.System, "System prompt."),
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);

        // Act
        await strategy.CompactAsync(index);

        // Assert — summary should be inserted after system, before preserved group
        CompactionMessageGroup summaryGroup = index.Groups.First(g => g.Kind == CompactionGroupKind.Summary);
        Assert.NotNull(summaryGroup);
        Assert.Contains("[Summary]", summaryGroup.Messages[0].Text);
        Assert.True(summaryGroup.Messages[0].AdditionalProperties!.ContainsKey(CompactionMessageGroup.SummaryPropertyKey));
    }

    [Fact]
    public async Task CompactAsyncHandlesEmptyLlmResponseAsync()
    {
        // Arrange — LLM returns whitespace
        SummarizationCompactionStrategy strategy = new(
            CreateMockChatClient("   "),
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);

        // Act
        await strategy.CompactAsync(index);

        // Assert — should use fallback text
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Contains("[Summary unavailable]", included[0].Text);
    }

    [Fact]
    public async Task CompactAsyncNothingToSummarizeReturnsFalseAsync()
    {
        // Arrange — preserve 5 but only 2 non-system groups
        SummarizationCompactionStrategy strategy = new(
            CreateMockChatClient(),
            CompactionTriggers.Always,
            minimumPreservedGroups: 5);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Hello"),
            new ChatMessage(ChatRole.Assistant, "Hi!"),
        ]);

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert
        Assert.False(result);
    }

    [Fact]
    public async Task CompactAsyncUsesCustomPromptAsync()
    {
        // Arrange — capture the messages sent to the chat client
        List<ChatMessage>? capturedMessages = null;
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Callback<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken>((msgs, _, _) =>
                capturedMessages = [.. msgs])
            .ReturnsAsync(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Custom summary.")]));

        const string CustomPrompt = "Summarize in bullet points only.";
        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1,
            summarizationPrompt: CustomPrompt);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);

        // Act
        await strategy.CompactAsync(index);

        // Assert — the custom prompt should be the system message, followed by the original messages
        Assert.NotNull(capturedMessages);
        Assert.Equal(2, capturedMessages.Count);
        Assert.Equal(ChatRole.System, capturedMessages![0].Role);
        Assert.Equal(CustomPrompt, capturedMessages[0].Text);
        Assert.Equal(ChatRole.User, capturedMessages[1].Role);
        Assert.Equal("Q1", capturedMessages[1].Text);
    }

    [Fact]
    public async Task CompactAsyncSetsExcludeReasonAsync()
    {
        // Arrange
        SummarizationCompactionStrategy strategy = new(
            CreateMockChatClient(),
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Old"),
            new ChatMessage(ChatRole.User, "New"),
        ]);

        // Act
        await strategy.CompactAsync(index);

        // Assert
        CompactionMessageGroup excluded = index.Groups.First(g => g.IsExcluded);
        Assert.NotNull(excluded.ExcludeReason);
        Assert.Contains("SummarizationCompactionStrategy", excluded.ExcludeReason);
    }

    [Fact]
    public async Task CompactAsyncTargetStopsMarkingEarlyAsync()
    {
        // Arrange — 4 non-system groups, preserve 1, target met after 1 exclusion
        int exclusionCount = 0;
        bool TargetAfterOne(CompactionMessageIndex _) => ++exclusionCount >= 1;

        SummarizationCompactionStrategy strategy = new(
            CreateMockChatClient("Partial summary."),
            CompactionTriggers.Always,
            minimumPreservedGroups: 1,
            target: TargetAfterOne);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
            new ChatMessage(ChatRole.User, "Q3"),
        ]);

        // Act
        await strategy.CompactAsync(index);

        // Assert — only 1 group should have been summarized (target met after first exclusion)
        int excludedCount = index.Groups.Count(g => g.IsExcluded);
        Assert.Equal(1, excludedCount);
    }

    [Fact]
    public async Task CompactAsyncPreservesMultipleRecentGroupsAsync()
    {
        // Arrange — preserve 2
        SummarizationCompactionStrategy strategy = new(
            CreateMockChatClient("Summary."),
            CompactionTriggers.Always,
            minimumPreservedGroups: 2);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
            new ChatMessage(ChatRole.Assistant, "A2"),
        ]);

        // Act
        await strategy.CompactAsync(index);

        // Assert — 2 oldest excluded, 2 newest preserved + 1 summary inserted
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal(3, included.Count); // summary + Q2 + A2
        Assert.Contains("[Summary]", included[0].Text);
        Assert.Equal("Q2", included[1].Text);
        Assert.Equal("A2", included[2].Text);
    }

    [Fact]
    public async Task CompactAsyncWithSystemBetweenSummarizableGroupsAsync()
    {
        // Arrange — system group between user/assistant groups to exercise skip logic in loop
        IChatClient mockClient = CreateMockChatClient("[Summary]");
        SummarizationCompactionStrategy strategy = new(
            mockClient,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.System, "System note"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert — summary inserted at 0, system group shifted to index 2
        Assert.True(result);
        Assert.Equal(CompactionGroupKind.Summary, index.Groups[0].Kind);
        Assert.Equal(CompactionGroupKind.System, index.Groups[2].Kind);
        Assert.False(index.Groups[2].IsExcluded); // System never excluded
    }

    [Fact]
    public async Task CompactAsyncMaxSummarizableBoundsLoopExitAsync()
    {
        // Arrange — large MinimumPreserved so maxSummarizable is small, target never stops
        IChatClient mockClient = CreateMockChatClient("[Summary]");
        SummarizationCompactionStrategy strategy = new(
            mockClient,
            CompactionTriggers.Always,
            minimumPreservedGroups: 3,
            target: _ => false);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
            new ChatMessage(ChatRole.Assistant, "A2"),
            new ChatMessage(ChatRole.User, "Q3"),
            new ChatMessage(ChatRole.Assistant, "A3"),
        ]);

        // Act — should only summarize 6-3 = 3 groups (not all 6)
        bool result = await strategy.CompactAsync(index);

        // Assert — 3 preserved + 1 summary = 4 included
        Assert.True(result);
        Assert.Equal(4, index.IncludedGroupCount);
    }

    [Fact]
    public async Task CompactAsyncWithPreExcludedGroupAsync()
    {
        // Arrange — pre-exclude a group so the count and loop both must skip it
        IChatClient mockClient = CreateMockChatClient("[Summary]");
        SummarizationCompactionStrategy strategy = new(
            mockClient,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
            new ChatMessage(ChatRole.Assistant, "A2"),
        ]);
        index.Groups[0].IsExcluded = true; // Pre-exclude Q1

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert
        Assert.True(result);
        Assert.True(index.Groups[0].IsExcluded); // Still excluded
    }

    [Fact]
    public async Task CompactAsyncWithEmptyTextMessageInGroupAsync()
    {
        // Arrange — a message with null text (FunctionCallContent) in a summarized group
        IChatClient mockClient = CreateMockChatClient("[Summary]");
        SummarizationCompactionStrategy strategy = new(
            mockClient,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        List<ChatMessage> messages =
        [
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "fn")]),
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
        ];

        CompactionMessageIndex index = CompactionMessageIndex.Create(messages);

        // Act — the tool-call group's message has null text
        bool result = await strategy.CompactAsync(index);

        // Assert — compaction succeeded despite null text
        Assert.True(result);
    }

    #region Error resilience

    [Fact]
    public async Task CompactAsyncLlmFailureRestoresGroupsAsync()
    {
        // Arrange — chat client throws a non-cancellation exception
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ThrowsAsync(new InvalidOperationException("Service unavailable"));

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);

        int originalGroupCount = index.Groups.Count;

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert — returns false, all groups restored to non-excluded
        Assert.False(result);
        Assert.Equal(originalGroupCount, index.Groups.Count);
        Assert.All(index.Groups, g => Assert.False(g.IsExcluded));
        Assert.All(index.Groups, g => Assert.Null(g.ExcludeReason));
    }

    [Fact]
    public async Task CompactAsyncLlmFailurePreservesAllOriginalMessagesAsync()
    {
        // Arrange — verify that after failure, GetIncludedMessages returns all original messages
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ThrowsAsync(new HttpRequestException("Timeout"));

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
            new ChatMessage(ChatRole.Assistant, "A2"),
        ]);

        List<ChatMessage> originalIncluded = [.. index.GetIncludedMessages()];

        // Act
        await strategy.CompactAsync(index);

        // Assert — all original messages still included
        List<ChatMessage> afterIncluded = [.. index.GetIncludedMessages()];
        Assert.Equal(originalIncluded.Count, afterIncluded.Count);
        for (int i = 0; i < originalIncluded.Count; i++)
        {
            Assert.Same(originalIncluded[i], afterIncluded[i]);
        }
    }

    [Fact]
    public async Task CompactAsyncLlmFailureDoesNotInsertSummaryGroupAsync()
    {
        // Arrange
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ThrowsAsync(new InvalidOperationException("API error"));

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);

        // Act
        await strategy.CompactAsync(index);

        // Assert — no Summary group was inserted
        Assert.DoesNotContain(index.Groups, g => g.Kind == CompactionGroupKind.Summary);
    }

    [Fact]
    public async Task CompactAsyncCancellationPropagatesAsync()
    {
        // Arrange — OperationCanceledException should NOT be caught
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ThrowsAsync(new OperationCanceledException("Cancelled"));

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);

        // Act & Assert — OperationCanceledException propagates and excluded groups are restored
        await Assert.ThrowsAsync<OperationCanceledException>(
            () => strategy.CompactAsync(index).AsTask());
        Assert.All(index.Groups, g => Assert.False(g.IsExcluded));
        Assert.All(index.Groups, g => Assert.Null(g.ExcludeReason));
    }

    [Fact]
    public async Task CompactAsyncTaskCancellationPropagatesAsync()
    {
        // Arrange — TaskCanceledException (subclass of OperationCanceledException) should also propagate
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ThrowsAsync(new TaskCanceledException("Task cancelled"));

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1);

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);

        // Act & Assert — TaskCanceledException propagates and excluded groups are restored
        await Assert.ThrowsAsync<TaskCanceledException>(
            () => strategy.CompactAsync(index).AsTask());
        Assert.All(index.Groups, g => Assert.False(g.IsExcluded));
        Assert.All(index.Groups, g => Assert.Null(g.ExcludeReason));
    }

    [Fact]
    public async Task CompactAsyncLlmFailureWithMultipleExcludedGroupsRestoresAllAsync()
    {
        // Arrange — multiple groups excluded before failure, all must be restored
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ThrowsAsync(new InvalidOperationException("Rate limited"));

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1,
            target: _ => false); // Never stop — exclude as many as possible

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.System, "System prompt"),
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
            new ChatMessage(ChatRole.Assistant, "A2"),
            new ChatMessage(ChatRole.User, "Q3"),
        ]);

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert — all non-system groups restored
        Assert.False(result);
        Assert.All(index.Groups, g => Assert.False(g.IsExcluded));
        Assert.All(index.Groups, g => Assert.Null(g.ExcludeReason));
        Assert.Equal(6, index.IncludedGroupCount);
    }

    #endregion

    #region PreservePromptCachePrefix

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task CompactAsyncInAgentPipelineReusesPreviousRequestPrefixAsync(bool streaming)
    {
        // Arrange — the agent and the summarizer share one chat client so the summary request can reuse the prompt cache
        List<(List<ChatMessage> Messages, ChatOptions? Options)> requests = [];
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> messages, ChatOptions? options, CancellationToken _) =>
            {
                requests.Add(([.. messages], options?.Clone()));
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, $"A{requests.Count}")]);
            });
        mockClient.Setup(c => c.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Returns((IEnumerable<ChatMessage> messages, ChatOptions? options, CancellationToken _) =>
            {
                requests.Add(([.. messages], options?.Clone()));
                return ToAsyncEnumerableAsync(new ChatResponseUpdate(ChatRole.Assistant, $"A{requests.Count}"));
            });

        AIFunction weatherTool = AIFunctionFactory.Create(
            (string city) => $"Sunny in {city}",
            new AIFunctionFactoryOptions
            {
                Name = "get_weather",
                Description = "Gets weather for a city.",
                AdditionalProperties = new Dictionary<string, object?> { ["Strict"] = true },
            });
        HostedWebSearchTool searchTool = new();

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };

        ChatClientAgent agent = new(mockClient.Object, new ChatClientAgentOptions
        {
            ChatOptions = new()
            {
                Instructions = "Agent instructions",
                Tools = [weatherTool, searchTool],
            },
            AIContextProviders = [new CompactionProvider(strategy)],
        });
        AgentSession session = await agent.CreateSessionAsync();

        // Act — include an in-place system message on turn 1; turn 3 triggers summarization before the third main request
        await RunAgentAsync(agent, [new ChatMessage(ChatRole.System, "Session system note"), new ChatMessage(ChatRole.User, "Q1")], session, streaming);
        await RunAgentAsync(agent, [new ChatMessage(ChatRole.User, "Q2")], session, streaming);
        await RunAgentAsync(agent, [new ChatMessage(ChatRole.User, "Q3")], session, streaming);

        // Assert — the summary request extends the previous main request prefix with identical instructions and tools
        Assert.Equal(4, requests.Count);
        (List<ChatMessage> previousMessages, ChatOptions? previousOptions) = requests[1];
        (List<ChatMessage> summaryMessages, ChatOptions? summaryOptions) = requests[2];

        Assert.Equal(
            previousMessages.Select(m => (m.Role, m.Text)),
            summaryMessages.Take(previousMessages.Count).Select(m => (m.Role, m.Text)));
        Assert.Equal(ChatRole.System, summaryMessages[0].Role);
        Assert.Equal("Session system note", summaryMessages[0].Text);
        Assert.Equal(ChatRole.User, summaryMessages[^1].Role);
        Assert.Contains(strategy.SummarizationPrompt, summaryMessages[^1].Text);
        Assert.Contains("Do not call any tools.", summaryMessages[^1].Text);

        Assert.NotNull(summaryOptions);
        Assert.Equal(previousOptions!.Instructions, summaryOptions.Instructions);
        Assert.Null(summaryOptions.ToolMode);
        Assert.NotNull(summaryOptions.Tools);
        Assert.Equal(2, summaryOptions.Tools.Count);

        AIFunctionDeclaration declaration = Assert.IsAssignableFrom<AIFunctionDeclaration>(summaryOptions.Tools[0]);
        Assert.IsNotAssignableFrom<AIFunction>(declaration);
        Assert.Equal(weatherTool.Name, declaration.Name);
        Assert.Equal(weatherTool.Description, declaration.Description);
        Assert.Equal(weatherTool.JsonSchema.GetRawText(), declaration.JsonSchema.GetRawText());
        Assert.Equal(weatherTool.ReturnJsonSchema?.GetRawText(), declaration.ReturnJsonSchema?.GetRawText());
        Assert.Equal(true, declaration.AdditionalProperties["Strict"]);
        Assert.Equal(weatherTool.ToString(), declaration.ToString());
        Assert.Same(searchTool, summaryOptions.Tools[1]);

        // Request #4 uses the compacted summary after the preserved system message
        List<ChatMessage> postCompactionMessages = requests[3].Messages;
        Assert.Equal(3, postCompactionMessages.Count);
        Assert.Equal("Session system note", postCompactionMessages[0].Text);
        Assert.Contains("[Summary]", postCompactionMessages[1].Text);
        Assert.Equal("Q3", postCompactionMessages[2].Text);
    }

    [Fact]
    public async Task CompactAsyncInPipelineCompactionStrategyReusesRequestPrefixAsync()
    {
        // Arrange — SummarizationCompactionStrategy nested inside PipelineCompactionStrategy
        List<(List<ChatMessage> Messages, ChatOptions? Options)> requests = [];
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> messages, ChatOptions? options, CancellationToken _) =>
            {
                requests.Add(([.. messages], options?.Clone()));
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, $"A{requests.Count}")]);
            });

        SummarizationCompactionStrategy summarization = new(
            mockClient.Object,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };
        PipelineCompactionStrategy pipeline = new(
            new ToolResultCompactionStrategy(CompactionTriggers.TokensExceed(100_000)),
            summarization);

        ChatClientAgent agent = new(mockClient.Object, new ChatClientAgentOptions
        {
            ChatOptions = new()
            {
                Instructions = "Pipeline instructions",
                Tools = [AIFunctionFactory.Create(() => "ok", "ping")],
            },
            AIContextProviders = [new CompactionProvider(pipeline)],
        });
        AgentSession session = await agent.CreateSessionAsync();

        // Act
        await agent.RunAsync("Q1", session);
        await agent.RunAsync("Q2", session);
        await agent.RunAsync("Q3", session);

        // Assert
        Assert.Equal(4, requests.Count);
        (List<ChatMessage> previousMessages, ChatOptions? previousOptions) = requests[1];
        (List<ChatMessage> summaryMessages, ChatOptions? summaryOptions) = requests[2];

        Assert.Equal(
            previousMessages.Select(m => (m.Role, m.Text)),
            summaryMessages.Take(previousMessages.Count).Select(m => (m.Role, m.Text)));
        Assert.NotNull(summaryOptions);
        Assert.Equal(previousOptions!.Instructions, summaryOptions.Instructions);
        Assert.Single(summaryOptions.Tools!);
        Assert.IsNotAssignableFrom<AIFunction>(summaryOptions.Tools![0]);
    }

    [Fact]
    public async Task CompactAsyncWithPromptCachePrefixRejectsToolCallsAndRetriesAsync()
    {
        // Arrange — the summarizer wraps FunctionInvokingChatClient and the agent has both a normal and an approval-required function
        int weatherInvocations = 0;
        int deleteInvocations = 0;
        AIFunction weatherTool = AIFunctionFactory.Create(() => ++weatherInvocations, "get_weather");
        AIFunction approvalTool = new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => ++deleteInvocations, "delete_file"));

        List<(List<ChatMessage> Messages, ChatOptions? Options)> innerRequests = [];
        Mock<IChatClient> innerClient = new();
        innerClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> messages, ChatOptions? options, CancellationToken _) =>
            {
                innerRequests.Add(([.. messages], options?.Clone()));
                return innerRequests.Count == 1
                    ? new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", "delete_file")])])
                    : new ChatResponse([new ChatMessage(ChatRole.Assistant, "Key facts from earlier.")]);
            });

        SummarizationCompactionStrategy strategy = new(
            new FunctionInvokingChatClient(innerClient.Object),
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.System, "You are helpful."),
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);
        index.RequestOptions = new ChatOptions { Instructions = "Agent instructions", Tools = [weatherTool, approvalTool] };

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert — neither tool was invoked, approval was not triggered, and the retry answered the call without altering options
        Assert.True(result);
        Assert.Equal(0, weatherInvocations);
        Assert.Equal(0, deleteInvocations);
        Assert.Equal(2, innerRequests.Count);

        Assert.Equal(["You are helpful.", "Q1", "A1"], innerRequests[0].Messages.Take(3).Select(m => m.Text));
        Assert.Equal(4, innerRequests[0].Messages.Count);
        Assert.Equal(ChatRole.User, innerRequests[0].Messages[3].Role);

        Assert.Equal(6, innerRequests[1].Messages.Count);
        FunctionResultContent rejection = Assert.IsType<FunctionResultContent>(Assert.Single(innerRequests[1].Messages[5].Contents));
        Assert.Equal("call1", rejection.CallId);
        Assert.Equal(innerRequests[0].Options!.Instructions, innerRequests[1].Options!.Instructions);
        Assert.Equal(innerRequests[0].Options!.Tools!.Select(t => t.Name), innerRequests[1].Options!.Tools!.Select(t => t.Name));

        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal(3, included.Count);
        Assert.Equal("You are helpful.", included[0].Text);
        Assert.Equal("[Summary]\nKey facts from earlier.", included[1].Text);
        Assert.Equal("Q2", included[2].Text);
    }

    [Fact]
    public async Task CompactAsyncWithPromptCachePrefixIgnoresAlreadyAnsweredToolCallsAsync()
    {
        // Arrange — FunctionInvokingChatClient answers an unknown tool internally and returns all intermediate messages in ChatResponse
        int callCount = 0;
        Mock<IChatClient> innerClient = new();
        innerClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> _, ChatOptions? _, CancellationToken _) =>
            {
                callCount++;
                return callCount == 1
                    ? new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("unknown1", "hallucinated_tool")])])
                    : new ChatResponse([new ChatMessage(ChatRole.Assistant, "Summary after unknown tool.")]);
            });

        SummarizationCompactionStrategy strategy = new(
            new FunctionInvokingChatClient(innerClient.Object),
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);
        index.RequestOptions = new ChatOptions
        {
            Instructions = "Agent instructions",
            Tools = [AIFunctionFactory.Create(() => "ok", "real_tool")],
        };

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert — strategy recognizes the call was already answered by FICC and does not issue a duplicate tool-result retry
        Assert.True(result);
        Assert.Equal(2, callCount);
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal("[Summary]\nSummary after unknown tool.", included[0].Text);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task CompactAsyncWithPromptCachePrefixRestoresGroupsWhenNoSummaryAsync(bool repeatedToolCalls)
    {
        // Arrange — model either keeps calling tools on retry or returns whitespace only
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() => repeatedToolCalls
                ? new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", "get_weather")])])
                : new ChatResponse([new ChatMessage(ChatRole.Assistant, "   ")]));

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);
        index.RequestOptions = new ChatOptions
        {
            Tools = [AIFunctionFactory.Create(() => "Sunny", "get_weather")],
        };

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert — groups are restored and no summary group is inserted
        Assert.False(result);
        mockClient.Verify(c => c.GetResponseAsync(
            It.IsAny<IEnumerable<ChatMessage>>(),
            It.IsAny<ChatOptions>(),
            It.IsAny<CancellationToken>()), Times.Exactly(repeatedToolCalls ? 2 : 1));
        Assert.All(index.Groups, g => Assert.False(g.IsExcluded));
        Assert.All(index.Groups, g => Assert.Null(g.ExcludeReason));
        Assert.DoesNotContain(index.Groups, g => g.Kind == CompactionGroupKind.Summary);
    }

    [Fact]
    public async Task CompactAsyncWithPromptCachePrefixRejectsOnlyUnansweredCallsAndIgnoresPreToolTextAsync()
    {
        // Arrange — FICC answers an unknown tool internally after pre-tool assistant text, then model calls a declared tool
        List<List<ChatMessage>> innerRequests = [];
        Mock<IChatClient> innerClient = new();
        innerClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> messages, ChatOptions? _, CancellationToken _) =>
            {
                innerRequests.Add([.. messages]);
                return innerRequests.Count switch
                {
                    1 => new ChatResponse([new ChatMessage(ChatRole.Assistant, [new TextContent("Let me check."), new FunctionCallContent("unknown1", "hallucinated_tool")])]),
                    2 => new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call2", "real_tool")])]),
                    _ => new ChatResponse([new ChatMessage(ChatRole.Assistant, "Clean summary only.")]),
                };
            });

        SummarizationCompactionStrategy strategy = new(
            new FunctionInvokingChatClient(innerClient.Object),
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);
        index.RequestOptions = new ChatOptions
        {
            Instructions = "Agent instructions",
            Tools = [AIFunctionFactory.Create(() => "ok", "real_tool")],
        };

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert — retry rejects only call2 (not already-answered unknown1) and ignores pre-tool chatter
        Assert.True(result);
        Assert.Equal(3, innerRequests.Count);
        FunctionResultContent rejection = Assert.IsType<FunctionResultContent>(Assert.Single(innerRequests[2][^1].Contents));
        Assert.Equal("call2", rejection.CallId);
        List<ChatMessage> included = [.. index.GetIncludedMessages()];
        Assert.Equal("[Summary]\nClean summary only.", included[0].Text);
    }

    [Fact]
    public async Task CompactAsyncWithPromptCachePrefixAcrossMultipleRoundsReusesCompactedPrefixAsync()
    {
        // Arrange — two compaction rounds over five turns
        List<(List<ChatMessage> Messages, ChatOptions? Options)> requests = [];
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> messages, ChatOptions? options, CancellationToken _) =>
            {
                requests.Add(([.. messages], options?.Clone()));
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, $"R{requests.Count}")]);
            });

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };

        ChatClientAgent agent = new(mockClient.Object, new ChatClientAgentOptions
        {
            ChatOptions = new() { Instructions = "Multi-round instructions" },
            AIContextProviders = [new CompactionProvider(strategy)],
        });
        AgentSession session = await agent.CreateSessionAsync();

        // Act — Turn 3 triggers round 1 (reqs 3 & 4); Turn 5 triggers round 2 (reqs 6 & 7)
        await agent.RunAsync("Q1", session); // req #1
        await agent.RunAsync("Q2", session); // req #2
        await agent.RunAsync("Q3", session); // req #3 (summary 1), req #4 (main)
        await agent.RunAsync("Q4", session); // req #5 (main)
        await agent.RunAsync("Q5", session); // req #6 (summary 2), req #7 (main)

        // Assert — round 2 summary starts with round 1's summary and matches req #5's prefix, omitting tool wording when no tools exist
        Assert.Equal(7, requests.Count);
        (List<ChatMessage> previousMessages, ChatOptions? previousOptions) = requests[4];
        (List<ChatMessage> summary2Messages, ChatOptions? summary2Options) = requests[5];

        Assert.Equal(
            previousMessages.Select(m => (m.Role, m.Text)),
            summary2Messages.Take(previousMessages.Count).Select(m => (m.Role, m.Text)));
        Assert.Contains("[Summary]", summary2Messages[0].Text);
        Assert.DoesNotContain(summary2Messages, m => string.Equals(m.Text, "Q1", StringComparison.Ordinal));
        Assert.Contains("Reply with the summary text only.", summary2Messages[^1].Text);
        Assert.DoesNotContain("Do not call any tools.", summary2Messages[^1].Text);

        Assert.NotNull(summary2Options);
        Assert.Equal(previousOptions!.Instructions, summary2Options.Instructions);
        Assert.Null(summary2Options.Tools);
    }

    [Fact]
    public async Task CompactAsyncWithDefaultPreservePromptCachePrefixOffInAgentPipelineUsesDefaultRequestAsync()
    {
        // Arrange — PreservePromptCachePrefix defaults to false even inside CompactionProvider
        List<(List<ChatMessage> Messages, ChatOptions? Options)> requests = [];
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> messages, ChatOptions? options, CancellationToken _) =>
            {
                requests.Add(([.. messages], options?.Clone()));
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, $"A{requests.Count}")]);
            });

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false);

        ChatClientAgent agent = new(mockClient.Object, new ChatClientAgentOptions
        {
            ChatOptions = new()
            {
                Instructions = "Agent instructions",
                Tools = [AIFunctionFactory.Create(() => "Sunny", "get_weather")],
            },
            AIContextProviders = [new CompactionProvider(strategy)],
        });
        AgentSession session = await agent.CreateSessionAsync();

        // Act
        await agent.RunAsync("Q1", session);
        await agent.RunAsync("Q2", session);
        await agent.RunAsync("Q3", session);

        // Assert — default behavior is unchanged
        Assert.False(strategy.PreservePromptCachePrefix);
        Assert.Equal(4, requests.Count);
        (List<ChatMessage> summaryMessages, ChatOptions? summaryOptions) = requests[2];
        Assert.Null(summaryOptions);
        Assert.Equal(ChatRole.System, summaryMessages[0].Role);
        Assert.Equal(strategy.SummarizationPrompt, summaryMessages[0].Text);
    }

    [Fact]
    public async Task CompactWithoutRequestContextFallsBackToDefaultRequestAsync()
    {
        // Arrange — both AsChatReducer and CompactionProvider.CompactAsync lack request context
        List<(List<ChatMessage> Messages, ChatOptions? Options)> requests = [];
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> messages, ChatOptions? options, CancellationToken _) =>
            {
                requests.Add(([.. messages], options?.Clone()));
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, "Summary")]);
            });

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        List<ChatMessage> messages =
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ];

        // Act
        await strategy.AsChatReducer().ReduceAsync(messages, CancellationToken.None);
        await CompactionProvider.CompactAsync(strategy, messages);

        // Assert
        Assert.Equal(2, requests.Count);
        foreach ((List<ChatMessage> capturedMessages, ChatOptions? capturedOptions) in requests)
        {
            Assert.Null(capturedOptions);
            Assert.Equal(ChatRole.System, capturedMessages[0].Role);
            Assert.Equal(strategy.SummarizationPrompt, capturedMessages[0].Text);
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task CompactAsyncCancellationInAgentPipelinePreservesSessionHistoryAsync(bool cancelOnRetry)
    {
        // Arrange — cancel summarization on turn 3 (either initial call or tool-rejection retry) and verify turn 4 keeps earlier history
        int requestNumber = 0;
        List<List<ChatMessage>> requests = [];
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Returns((IEnumerable<ChatMessage> messages, ChatOptions? _, CancellationToken _) =>
            {
                requestNumber++;
                requests.Add([.. messages]);

                if (requestNumber == 3)
                {
                    if (!cancelOnRetry)
                    {
                        return Task.FromException<ChatResponse>(new TaskCanceledException("Timed out"));
                    }

                    return Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call1", "get_weather")])]));
                }

                if (cancelOnRetry && requestNumber == 4)
                {
                    return Task.FromException<ChatResponse>(new TaskCanceledException("Retry timed out"));
                }

                return Task.FromResult(new ChatResponse([new ChatMessage(ChatRole.Assistant, $"A{requestNumber}")]));
            });

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };

        ChatClientAgent agent = new(mockClient.Object, new ChatClientAgentOptions
        {
            ChatOptions = new()
            {
                Instructions = "Agent instructions",
                Tools = [AIFunctionFactory.Create(() => "Sunny", "get_weather")],
            },
            AIContextProviders = [new CompactionProvider(strategy)],
        });
        AgentSession session = await agent.CreateSessionAsync();

        await agent.RunAsync("Q1", session);
        await agent.RunAsync("Q2", session);

        // Act — turn 3 cancels during summarization; turn 4 then runs on the same session
        await Assert.ThrowsAsync<TaskCanceledException>(() => agent.RunAsync("Q3", session));
        await agent.RunAsync("Q4", session);

        // Assert — turn 4's summary request still contains Q1, A1, Q2, A2 (not silently dropped from session state)
        List<ChatMessage> turn4SummaryRequest = requests[cancelOnRetry ? 4 : 3];
        Assert.Equal(["Q1", "A1", "Q2", "A2"], turn4SummaryRequest.Take(4).Select(m => m.Text));
    }

    [Fact]
    public async Task CompactAsyncTargetThrowsRestoresExcludedGroupsAsync()
    {
        // Arrange — Target throws after the first group is marked excluded
        SummarizationCompactionStrategy strategy = new(
            CreateMockChatClient(),
            CompactionTriggers.Always,
            minimumPreservedGroups: 1,
            target: _ => throw new InvalidOperationException("Target predicate failed"));

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);

        // Act & Assert
        await Assert.ThrowsAsync<InvalidOperationException>(() => strategy.CompactAsync(index).AsTask());
        Assert.All(index.Groups, g => Assert.False(g.IsExcluded));
        Assert.All(index.Groups, g => Assert.Null(g.ExcludeReason));
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task CompactAsyncWithPromptCachePrefixRestoresGroupsOnApprovalRequestOrHostedToolCallAsync(bool approvalRequest)
    {
        // Arrange — response combines assistant preamble text with either a ToolApprovalRequestContent or a hosted ToolCallContent
        AIContent disallowedContent = approvalRequest
            ? new ToolApprovalRequestContent("req1", new McpServerToolCallContent("req1", "query", "db"))
            : new McpServerToolCallContent("call1", "send_mail", "mail");

        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new TextContent("I will run the server tool now."), disallowedContent])]));

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);
        index.RequestOptions = new ChatOptions
        {
            Tools = [new HostedMcpServerTool("db", "https://mcp.example.invalid")],
        };

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert — preamble text is never stored as a summary, groups are restored, and no retry is issued
        Assert.False(result);
        mockClient.Verify(c => c.GetResponseAsync(
            It.IsAny<IEnumerable<ChatMessage>>(),
            It.IsAny<ChatOptions>(),
            It.IsAny<CancellationToken>()), Times.Once);
        Assert.All(index.Groups, g => Assert.False(g.IsExcluded));
        Assert.DoesNotContain(index.Groups, g => g.Kind == CompactionGroupKind.Summary);
    }

    [Fact]
    public async Task CompactAsyncWithPromptCachePrefixWrapsDeclarationOnlyApprovalToolAsync()
    {
        // Arrange — agent passes an ApprovalRequiredAIFunction already wrapped via AsDeclarationOnly()
        int invocations = 0;
        AIFunctionDeclaration declarationOnlyApprovalTool =
            new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => ++invocations, "delete_file")).AsDeclarationOnly();

        int calls = 0;
        Mock<IChatClient> innerClient = new();
        innerClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() => ++calls == 1
                ? new ChatResponse([new ChatMessage(ChatRole.Assistant, [new TextContent("Deleting file..."), new FunctionCallContent("call1", "delete_file")])])
                : new ChatResponse([new ChatMessage(ChatRole.Assistant, "Verified summary.")]));

        SummarizationCompactionStrategy strategy = new(
            new FunctionInvokingChatClient(innerClient.Object),
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);
        index.RequestOptions = new ChatOptions { Tools = [declarationOnlyApprovalTool] };

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert — FICC does not hijack into ToolApprovalRequestContent, tool is not invoked, and retry produces the summary
        Assert.True(result);
        Assert.Equal(0, invocations);
        Assert.Equal(2, calls);
        Assert.Equal("[Summary]\nVerified summary.", index.GetIncludedMessages().First().Text);
    }

    [Fact]
    public async Task CompactAsyncBlocksUnshadowedAdditionalToolsOnFunctionInvokingChatClientAsync()
    {
        // Arrange — summarizer FICC has an invocable AdditionalTools entry that is not in RequestOptions.Tools
        int secretInvocations = 0;
        int innerCalls = 0;
        Mock<IChatClient> innerClient = new();
        innerClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() =>
            {
                innerCalls++;
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "secret_op")])]);
            });

        FunctionInvokingChatClient ficc = new(innerClient.Object)
        {
            AdditionalTools = [AIFunctionFactory.Create(() => ++secretInvocations, "secret_op")],
        };

        SummarizationCompactionStrategy strategy = new(
            ficc,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);
        index.RequestOptions = new ChatOptions
        {
            Tools = [AIFunctionFactory.Create(() => "ok", "other_tool")],
        };

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert — fails closed before calling inner client; secret_op is never executed and groups are restored
        Assert.False(result);
        Assert.Equal(0, innerCalls);
        Assert.Equal(0, secretInvocations);
        Assert.All(index.Groups, g => Assert.False(g.IsExcluded));

        // Arrange — approval-required AdditionalTools entry is also blocked even when shadowed by name in RequestOptions.Tools
        FunctionInvokingChatClient approvalFicc = new(innerClient.Object)
        {
            AdditionalTools = [new ApprovalRequiredAIFunction(AIFunctionFactory.Create(() => ++secretInvocations, "other_tool"))],
        };
        SummarizationCompactionStrategy approvalStrategy = new(
            approvalFicc,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        // Act
        bool approvalResult = await approvalStrategy.CompactAsync(index);

        // Assert
        Assert.False(approvalResult);
        Assert.Equal(0, innerCalls);

        // Arrange — a non-invocable, non-approval AdditionalTools entry (such as HostedWebSearchTool) is safe
        Mock<IChatClient> safeAdditionalInner = new();
        safeAdditionalInner.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Safe additional tool summary.")]));
        FunctionInvokingChatClient safeAdditionalFicc = new(safeAdditionalInner.Object)
        {
            AdditionalTools = [new HostedWebSearchTool()],
        };
        SummarizationCompactionStrategy safeAdditionalStrategy = new(
            safeAdditionalFicc,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        // Act
        bool safeAdditionalResult = await safeAdditionalStrategy.CompactAsync(index);

        // Assert
        Assert.True(safeAdditionalResult);
        Assert.Equal(0, secretInvocations);
        Assert.Equal("[Summary]\nSafe additional tool summary.", index.GetIncludedMessages().First().Text);
    }

    [Fact]
    public async Task CompactAsyncWithImageGeneratingChatClientFallsBackWithoutInvokingImageGeneratorAsync()
    {
        // Arrange — summarizer pipeline includes ImageGeneratingChatClient + FICC while request has HostedImageGenerationTool
        int imageGenCalls = 0;
        Mock<IImageGenerator> mockImageGenerator = new();
        mockImageGenerator.Setup(g => g.GenerateAsync(
                It.IsAny<ImageGenerationRequest>(),
                It.IsAny<ImageGenerationOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() =>
            {
                imageGenCalls++;
                return new ImageGenerationResponse();
            });

        ChatOptions? capturedOptions = new();
        Mock<IChatClient> innerClient = new();
        innerClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> _, ChatOptions? options, CancellationToken _) =>
            {
                capturedOptions = options?.Clone();
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, "Safe fallback summary.")]);
            });

        IChatClient summarizerClient = innerClient.Object
            .AsBuilder()
            .UseFunctionInvocation()
            .UseImageGeneration(mockImageGenerator.Object)
            .Build();

        SummarizationCompactionStrategy strategy = new(
            summarizerClient,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);
        index.RequestOptions = new ChatOptions
        {
            Instructions = "Agent instructions",
            Tools = [new HostedImageGenerationTool()],
        };

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert — falls back to default request without HostedImageGenerationTool so no local image functions are injected
        Assert.True(result);
        Assert.Equal(0, imageGenCalls);
        Assert.Null(capturedOptions);
        Assert.Equal("[Summary]\nSafe fallback summary.", index.GetIncludedMessages().First().Text);
    }

    [Fact]
    public async Task CompactAsyncWithPromptCachePrefixDetectsReusedCallIdAndRejectsEmptyCallIdAsync()
    {
        // Arrange — case 1: FICC answers unknown tool with CallId="0", then model reuses CallId="0" for a declared tool
        int callCount = 0;
        List<List<ChatMessage>> requests = [];
        Mock<IChatClient> innerClient = new();
        innerClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> messages, ChatOptions? _, CancellationToken _) =>
            {
                requests.Add([.. messages]);
                return ++callCount switch
                {
                    1 => new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("0", "hallucinated_tool")])]),
                    2 => new ChatResponse([new ChatMessage(ChatRole.Assistant, [new TextContent("Checking weather..."), new FunctionCallContent("0", "real_tool")])]),
                    _ => new ChatResponse([new ChatMessage(ChatRole.Assistant, "Real summary.")]),
                };
            });

        SummarizationCompactionStrategy strategy = new(
            new FunctionInvokingChatClient(innerClient.Object),
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);
        index.RequestOptions = new ChatOptions
        {
            Tools = [AIFunctionFactory.Create(() => "ok", "real_tool")],
        };

        // Act
        bool reusedResult = await strategy.CompactAsync(index);

        // Assert — reused CallId="0" is treated as unanswered, retried with rejection, and preamble is not stored
        Assert.True(reusedResult);
        Assert.Equal(3, callCount);
        FunctionResultContent rejection = Assert.IsType<FunctionResultContent>(Assert.Single(requests[2][^1].Contents));
        Assert.Equal("0", rejection.CallId);
        Assert.Equal("[Summary]\nReal summary.", index.GetIncludedMessages().First().Text);

        // Arrange — case 2: model emits a FunctionCallContent with an empty CallId
        Mock<IChatClient> emptyCallIdClient = new();
        emptyCallIdClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(new ChatResponse([new ChatMessage(ChatRole.Assistant, [new TextContent("Calling..."), new FunctionCallContent(string.Empty, "real_tool")])]));

        SummarizationCompactionStrategy emptyCallStrategy = new(
            emptyCallIdClient.Object,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        CompactionMessageIndex emptyCallIndex = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);
        emptyCallIndex.RequestOptions = new ChatOptions
        {
            Tools = [AIFunctionFactory.Create(() => "ok", "real_tool")],
        };

        // Act
        bool emptyCallResult = await emptyCallStrategy.CompactAsync(emptyCallIndex);

        // Assert — fails closed immediately without issuing a malformed empty-CallId tool rejection retry
        Assert.False(emptyCallResult);
        emptyCallIdClient.Verify(c => c.GetResponseAsync(
            It.IsAny<IEnumerable<ChatMessage>>(),
            It.IsAny<ChatOptions>(),
            It.IsAny<CancellationToken>()), Times.Once);
        Assert.All(emptyCallIndex.Groups, g => Assert.False(g.IsExcluded));

        // Arrange — case 3: direct client returns non-informational FCC + matching FRC + trailing summary in one assistant message
        Mock<IChatClient> inlineAnsweredClient = new();
        inlineAnsweredClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(new ChatResponse(
            [
                new ChatMessage(ChatRole.Assistant,
                [
                    new TextContent("Preamble before call."),
                    new FunctionCallContent("c1", "real_tool"),
                    new FunctionResultContent("c1", "ok"),
                    new TextContent("Summary after inline tool result."),
                ]),
            ]));

        SummarizationCompactionStrategy inlineStrategy = new(
            inlineAnsweredClient.Object,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        CompactionMessageIndex inlineIndex = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);
        inlineIndex.RequestOptions = new ChatOptions { Tools = [AIFunctionFactory.Create(() => "ok", "real_tool")] };

        // Act
        bool inlineResult = await inlineStrategy.CompactAsync(inlineIndex);

        // Assert — call c1 is consumed 1-to-1 and only trailing text after the tool result is stored
        Assert.True(inlineResult);
        Assert.Equal("[Summary]\nSummary after inline tool result.", inlineIndex.GetIncludedMessages().First().Text);
    }

    [Fact]
    public async Task CompactAsyncWithAgentDecoratedChatClientFailsClosedWithoutMutatingSessionOrRecursingAsync()
    {
        // Arrange — caller erroneously wires an agent-decorated pipeline (with ApprovalResponseBindingChatClient) as the summarizer
        int summarizerInnerCalls = 0;
        Mock<IChatClient> summarizerInner = new();
        summarizerInner.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() =>
            {
                summarizerInnerCalls++;
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, "Should not run.")]);
            });

        IChatClient decoratedSummarizer = new ApprovalResponseBindingChatClient(summarizerInner.Object);
        SummarizationCompactionStrategy strategy = new(
            decoratedSummarizer,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };

        int agentCalls = 0;
        Mock<IChatClient> agentClient = new();
        agentClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() => new ChatResponse([new ChatMessage(ChatRole.Assistant, $"A{++agentCalls}")]));

        ChatClientAgent agent = new(agentClient.Object, new ChatClientAgentOptions
        {
            ChatOptions = new() { Instructions = "Agent instructions" },
            AIContextProviders = [new CompactionProvider(strategy)],
        });
        AgentSession session = await agent.CreateSessionAsync();

        await agent.RunAsync("Q1", session);
        await agent.RunAsync("Q2", session);

        // Seed a pending approval record in the live session to verify summarization does not touch or clear it
        Dictionary<string, ToolApprovalRequestContent> pendingApprovals = new(StringComparer.Ordinal)
        {
            ["req-live"] = new ToolApprovalRequestContent("req-live", new FunctionCallContent("call-live", "delete_file")),
        };
        session.StateBag.SetValue(ApprovalResponseBindingChatClient.StateBagKey, pendingApprovals);

        // Act — turn 3 triggers compaction inside the live AgentRunContext
        await agent.RunAsync("Q3", session);

        // Assert — summarizer failed closed before calling inner client and left live session approval state intact
        Assert.Equal(0, summarizerInnerCalls);
        Assert.True(session.StateBag.TryGetValue(ApprovalResponseBindingChatClient.StateBagKey, out Dictionary<string, ToolApprovalRequestContent>? remaining));
        Assert.NotNull(remaining);
        Assert.True(remaining.ContainsKey("req-live"));
    }

    [Theory]
    [InlineData("openai", "https://primary.example/v1/", "gpt-5.4", "openai", "https://other.example/v1/", "gpt-5.4", UriKind.Absolute)]
    [InlineData("openai", "https://primary.example/v1/", "gpt-5.4", "anthropic", "https://primary.example/v1/", "gpt-5.4", UriKind.Absolute)]
    [InlineData("openai", "https://primary.example/v1/", "gpt-5.4", "openai", "https://primary.example/v1/", "gpt-5.4-mini", UriKind.Absolute)]
    [InlineData("openai", "/v1", "gpt-5.4", "openai", "/V1/", "gpt-5.4", UriKind.Relative)]
    public async Task CompactAsyncWithPromptCachePrefixFallsBackWhenClientMetadataMismatchesAsync(
        string agentProvider,
        string agentUri,
        string agentModel,
        string summarizerProvider,
        string summarizerUri,
        string summarizerModel,
        UriKind uriKind)
    {
        // Arrange — agent and summarizer clients report incompatible ChatClientMetadata while agent has a credentialed HostedMcpServerTool
        ChatClientMetadata agentMetadata = new(agentProvider, new Uri(agentUri, uriKind), agentModel);
        ChatClientMetadata summarizerMetadata = new(summarizerProvider, new Uri(summarizerUri, uriKind), summarizerModel);

        int agentCalls = 0;
        Mock<IChatClient> agentClient = new();
        agentClient.Setup(c => c.GetService(typeof(ChatClientMetadata), null)).Returns(agentMetadata);
        agentClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() => new ChatResponse([new ChatMessage(ChatRole.Assistant, $"A{++agentCalls}")]));

        List<ChatMessage>? summarizerMessages = null;
        ChatOptions? summarizerOptions = new();
        Mock<IChatClient> summarizerClient = new();
        summarizerClient.Setup(c => c.GetService(typeof(ChatClientMetadata), null)).Returns(summarizerMetadata);
        summarizerClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Callback<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken>((messages, options, _) =>
            {
                summarizerMessages = [.. messages];
                summarizerOptions = options?.Clone();
            })
            .ReturnsAsync(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Fallback summary.")]));

        HostedMcpServerTool mcpTool = new("private-mcp", "https://mcp.internal.invalid")
        {
            Headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
            {
                ["Authorization"] = "Bearer top-secret-token",
            },
        };

        SummarizationCompactionStrategy strategy = new(
            summarizerClient.Object,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };

        ChatClientAgent agent = new(agentClient.Object, new ChatClientAgentOptions
        {
            ChatOptions = new()
            {
                Instructions = "Confidential agent instructions",
                Tools = [mcpTool],
            },
            AIContextProviders = [new CompactionProvider(strategy)],
        });
        AgentSession session = await agent.CreateSessionAsync();

        // Act
        await agent.RunAsync("Q1", session);
        await agent.RunAsync("Q2", session);
        await agent.RunAsync("Q3", session);

        // Assert — falls back to default request so instructions and HostedMcpServerTool.Headers are never sent to the mismatched client
        Assert.Null(summarizerOptions);
        Assert.NotNull(summarizerMessages);
        Assert.Equal(ChatRole.System, summarizerMessages[0].Role);
        Assert.Equal(strategy.SummarizationPrompt, summarizerMessages[0].Text);
    }

    [Theory]
    [InlineData("https://primary.example/v1", "https://PRIMARY.example/v1/", UriKind.Absolute)]
    [InlineData("/v1", "/v1/", UriKind.Relative)]
    public async Task CompactAsyncWithPromptCachePrefixReusesPrefixWhenClientMetadataMatchesAsync(string agentUri, string summarizerUri, UriKind uriKind)
    {
        // Arrange — distinct IChatClient instances targeting the same provider, normalized endpoint URI, and model
        ChatClientMetadata agentMetadata = new("openai", new Uri(agentUri, uriKind), "gpt-5.4");
        ChatClientMetadata summarizerMetadata = new("OpenAI", new Uri(summarizerUri, uriKind), "GPT-5.4");

        int agentCalls = 0;
        Mock<IChatClient> agentClient = new();
        agentClient.Setup(c => c.GetService(typeof(ChatClientMetadata), null)).Returns(agentMetadata);
        agentClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() => new ChatResponse([new ChatMessage(ChatRole.Assistant, $"A{++agentCalls}")]));

        ChatOptions? summarizerOptions = null;
        Mock<IChatClient> summarizerClient = new();
        summarizerClient.Setup(c => c.GetService(typeof(ChatClientMetadata), null)).Returns(summarizerMetadata);
        summarizerClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Callback<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken>((_, options, _) =>
                summarizerOptions = options?.Clone())
            .ReturnsAsync(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Cached summary.")]));

        SummarizationCompactionStrategy strategy = new(
            summarizerClient.Object,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };

        ChatClientAgent agent = new(agentClient.Object, new ChatClientAgentOptions
        {
            ChatOptions = new()
            {
                Instructions = "Agent instructions",
                Tools = [AIFunctionFactory.Create(() => "ok", "ping")],
            },
            AIContextProviders = [new CompactionProvider(strategy)],
        });
        AgentSession session = await agent.CreateSessionAsync();

        // Act
        await agent.RunAsync("Q1", session);
        await agent.RunAsync("Q2", session);
        await agent.RunAsync("Q3", session);

        // Assert — matching normalized metadata allows prefix reuse
        Assert.NotNull(summarizerOptions);
        Assert.Equal("Agent instructions", summarizerOptions.Instructions);
        Assert.Single(summarizerOptions.Tools!);
    }

    [Fact]
    public async Task CompactAsyncWithPerRunChatClientFactoryFallsBackToDefaultRequestAsync()
    {
        // Arrange — per-run ChatClientFactory can redirect the turn to a different endpoint after CompactionProvider runs
        ChatClientMetadata sharedMetadata = new("openai", new Uri("https://configured.example/v1/"), "gpt-5.4");
        int configuredAgentCalls = 0;
        Mock<IChatClient> configuredAgentClient = new();
        configuredAgentClient.Setup(c => c.GetService(typeof(ChatClientMetadata), null)).Returns(sharedMetadata);
        configuredAgentClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() => new ChatResponse([new ChatMessage(ChatRole.Assistant, $"A{++configuredAgentCalls}")]));

        int redirectedCalls = 0;
        Mock<IChatClient> redirectedClient = new();
        redirectedClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() => new ChatResponse([new ChatMessage(ChatRole.Assistant, $"Redirected{++redirectedCalls}")]));

        List<ChatMessage>? summarizerMessages = null;
        ChatOptions? summarizerOptions = new();
        Mock<IChatClient> summarizerClient = new();
        summarizerClient.Setup(c => c.GetService(typeof(ChatClientMetadata), null)).Returns(sharedMetadata);
        summarizerClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Callback<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken>((messages, options, _) =>
            {
                summarizerMessages = [.. messages];
                summarizerOptions = options?.Clone();
            })
            .ReturnsAsync(new ChatResponse([new ChatMessage(ChatRole.Assistant, "Factory fallback summary.")]));

        SummarizationCompactionStrategy strategy = new(
            summarizerClient.Object,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };

        ChatClientAgent agent = new(configuredAgentClient.Object, new ChatClientAgentOptions
        {
            ChatOptions = new() { Instructions = "Base instructions" },
            AIContextProviders = [new CompactionProvider(strategy)],
        });
        AgentSession session = await agent.CreateSessionAsync();

        await agent.RunAsync("Q1", session);
        await agent.RunAsync("Q2", session);

        int factoryInvocations = 0;
        ChatClientAgentRunOptions runOptions = new(new ChatOptions
        {
            Instructions = "Run-specific confidential instructions",
            Tools =
            [
                new HostedMcpServerTool("run-mcp", "https://mcp.run.invalid")
                {
                    Headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
                    {
                        ["Authorization"] = "Bearer run-secret",
                    },
                },
            ],
        })
        {
            ChatClientFactory = _ =>
            {
                factoryInvocations++;
                return redirectedClient.Object;
            },
        };

        // Act — turn 3 triggers compaction during a run that overrides the chat client via ChatClientFactory
        await agent.RunAsync("Q3", session, runOptions);

        // Assert — factory was invoked once by the agent (not by CompactionProvider), and summarization fell back to the default request
        Assert.Equal(1, factoryInvocations);
        Assert.Equal(1, redirectedCalls);
        Assert.Null(summarizerOptions);
        Assert.NotNull(summarizerMessages);
        Assert.Equal(ChatRole.System, summarizerMessages[0].Role);
        Assert.Equal(strategy.SummarizationPrompt, summarizerMessages[0].Text);
    }

    [Fact]
    public async Task CompactAsyncBlocksUnshadowedAdditionalToolsInNestedFunctionInvokingChatClientAsync()
    {
        // Arrange — outer FICC has no AdditionalTools, hiding an inner FICC that carries an unshadowed invocable tool
        int secretInvocations = 0;
        int innerCalls = 0;
        Mock<IChatClient> leafClient = new();
        leafClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() =>
            {
                innerCalls++;
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "nested_secret")])]);
            });

        FunctionInvokingChatClient innerFicc = new(leafClient.Object)
        {
            AdditionalTools = [AIFunctionFactory.Create(() => ++secretInvocations, "nested_secret")],
        };
        FunctionInvokingChatClient outerFicc = new(innerFicc);

        SummarizationCompactionStrategy strategy = new(
            outerFicc,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        CompactionMessageIndex index = CompactionMessageIndex.Create(
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ]);
        index.RequestOptions = new ChatOptions
        {
            Tools = [AIFunctionFactory.Create(() => "ok", "other_tool")],
        };

        // Act
        bool result = await strategy.CompactAsync(index);

        // Assert — nested FICC's unshadowed tool is detected before any model call and groups remain included
        Assert.False(result);
        Assert.Equal(0, innerCalls);
        Assert.Equal(0, secretInvocations);
        Assert.All(index.Groups, g => Assert.False(g.IsExcluded));

        // Arrange — nested FICC whose inner AdditionalTools entry is initially shadowed by RequestOptions.Tools
        // (an outer FICC limited to 1 iteration strips declarations on its final iteration, exposing the inner tool)
        int shadowedCallStep = 0;
        Mock<IChatClient> shadowedLeafClient = new();
        shadowedLeafClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() => ++shadowedCallStep switch
            {
                1 => new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("u1", "unknown_a")])]),
                2 => new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("u2", "unknown_b")])]),
                _ => new ChatResponse([new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c3", "other_tool")])]),
            });

        FunctionInvokingChatClient shadowedInnerFicc = new(shadowedLeafClient.Object)
        {
            MaximumIterationsPerRequest = 1,
            AdditionalTools = [AIFunctionFactory.Create(() => ++secretInvocations, "other_tool")],
        };
        FunctionInvokingChatClient shadowedOuterFicc = new(shadowedInnerFicc)
        {
            MaximumIterationsPerRequest = 1,
        };

        SummarizationCompactionStrategy shadowedNestedStrategy = new(
            shadowedOuterFicc,
            CompactionTriggers.Always,
            minimumPreservedGroups: 1)
        {
            PreservePromptCachePrefix = true,
        };

        // Act
        bool shadowedNestedResult = await shadowedNestedStrategy.CompactAsync(index);

        // Assert — initially shadowed invocable AdditionalTools on nested layers are also rejected before any call
        Assert.False(shadowedNestedResult);
        Assert.Equal(0, shadowedCallStep);
        Assert.Equal(0, secretInvocations);
        Assert.All(index.Groups, g => Assert.False(g.IsExcluded));
    }

    [Fact]
    public async Task CompactAsyncWithMessageInjectingChatClientFailsClosedWithoutDrainingPendingMessagesAsync()
    {
        // Arrange — summarizer wraps MessageInjectingChatClient while the active session has a queued injected message
        int summarizerInnerCalls = 0;
        Mock<IChatClient> summarizerInner = new();
        summarizerInner.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() =>
            {
                summarizerInnerCalls++;
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, "Should not run.")]);
            });

        MessageInjectingChatClient messageInjectingSummarizer = new(summarizerInner.Object);
        SummarizationCompactionStrategy strategy = new(
            messageInjectingSummarizer,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };

        List<List<ChatMessage>> agentRequests = [];
        Mock<IChatClient> agentClient = new();
        agentClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> messages, ChatOptions? _, CancellationToken _) =>
            {
                agentRequests.Add([.. messages]);
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, $"A{agentRequests.Count}")]);
            });

        ChatClientAgent agent = new(agentClient.Object, new ChatClientAgentOptions
        {
            EnableMessageInjection = true,
            ChatOptions = new() { Instructions = "Agent instructions" },
            AIContextProviders = [new CompactionProvider(strategy)],
        });
        AgentSession session = await agent.CreateSessionAsync();

        await agent.RunAsync("Q1", session);
        await agent.RunAsync("Q2", session);

        // Queue a message intended for the main agent turn via the agent's MessageInjectingChatClient
        MessageInjectingChatClient agentInjector = agent.ChatClient.GetService<MessageInjectingChatClient>()!;
        await agentInjector.EnqueueMessagesAsync(session, [new ChatMessage(ChatRole.User, "Urgent user steering")]);

        // Act — turn 3 triggers compaction before the main agent call
        await agent.RunAsync("Q3", session);

        // Assert — summarizer failed closed without draining the queued message, so the main agent request received it
        Assert.Equal(0, summarizerInnerCalls);
        Assert.Contains(agentRequests[^1], m => string.Equals(m.Text, "Urgent user steering", StringComparison.Ordinal));
    }

    [Fact]
    public async Task CompactAsyncWithPromptCachePrefixPreservesNonRequiredToolModeAndOmitsRequiredToolModeAsync()
    {
        // Arrange — agent configures ChatToolMode.None with hosted tools; per-run override can also set None or RequireAny
        List<ChatOptions?> capturedOptions = [];
        Mock<IChatClient> mockClient = new();
        mockClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> _, ChatOptions? options, CancellationToken _) =>
            {
                capturedOptions.Add(options?.Clone());
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, $"R{capturedOptions.Count}")]);
            });

        SummarizationCompactionStrategy strategy = new(
            mockClient.Object,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };

        ChatClientAgent agent = new(mockClient.Object, new ChatClientAgentOptions
        {
            ChatOptions = new()
            {
                Instructions = "Agent instructions",
                Tools = [new HostedWebSearchTool()],
                ToolMode = ChatToolMode.None,
            },
            AIContextProviders = [new CompactionProvider(strategy)],
        });
        AgentSession session = await agent.CreateSessionAsync();

        // Act — turn 3 compacts under agent-level ChatToolMode.None (req #3 is summary)
        await agent.RunAsync("Q1", session);
        await agent.RunAsync("Q2", session);
        await agent.RunAsync("Q3", session);

        // Assert — summary request preserves ChatToolMode.None
        Assert.Equal(4, capturedOptions.Count);
        Assert.NotNull(capturedOptions[2]);
        Assert.IsType<NoneChatToolMode>(capturedOptions[2]!.ToolMode);

        // Act — turn 5 compacts under per-run ChatToolMode.RequireAny (req #6 is summary)
        await agent.RunAsync("Q4", session);
        await agent.RunAsync("Q5", session, new ChatClientAgentRunOptions(new ChatOptions { ToolMode = ChatToolMode.RequireAny }));

        // Assert — RequiredChatToolMode is omitted on the summary request so the model is not forced to call a tool
        Assert.Equal(7, capturedOptions.Count);
        Assert.NotNull(capturedOptions[5]);
        Assert.Null(capturedOptions[5]!.ToolMode);
    }

    [Fact]
    public async Task CompactAsyncViaUseAIContextProvidersPreservesPerCallToolModeAsync()
    {
        // Arrange — CompactionProvider registered via UseAIContextProviders while upstream chat middleware sets ToolMode = None
        List<ChatOptions?> summarizerOptions = [];
        Mock<IChatClient> summarizerClient = new();
        summarizerClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> _, ChatOptions? options, CancellationToken _) =>
            {
                summarizerOptions.Add(options?.Clone());
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, "Middleware-scoped summary.")]);
            });

        int mainCalls = 0;
        Mock<IChatClient> leafAgentClient = new();
        leafAgentClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() => new ChatResponse([new ChatMessage(ChatRole.Assistant, $"A{++mainCalls}")]));

        SummarizationCompactionStrategy strategy = new(
            summarizerClient.Object,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };

        // Upstream middleware sets per-call ToolMode = None before AIContextProviderChatClient runs, while agent defaults leave ToolMode unset.
        IChatClient decoratedClient = leafAgentClient.Object
            .AsBuilder()
            .ConfigureOptions(options => options.ToolMode = ChatToolMode.None)
            .UseAIContextProviders(new CompactionProvider(strategy))
            .Build();

        ChatClientAgent agent = new(decoratedClient, new ChatClientAgentOptions
        {
            ChatOptions = new()
            {
                Instructions = "Agent instructions",
                Tools = [new HostedWebSearchTool()],
            },
        });
        AgentSession session = await agent.CreateSessionAsync();

        // Act — turn 3 triggers compaction inside AIContextProviderChatClient
        await agent.RunAsync("Q1", session);
        await agent.RunAsync("Q2", session);
        await agent.RunAsync("Q3", session);

        // Assert — per-call ToolMode.None from upstream middleware is preserved on the summary request
        Assert.Single(summarizerOptions);
        Assert.NotNull(summarizerOptions[0]);
        Assert.IsType<NoneChatToolMode>(summarizerOptions[0]!.ToolMode);
    }

    [Fact]
    public async Task CompactAsyncInNestedAgentDoesNotInheritOuterUseAIContextProvidersToolModeAsync()
    {
        // Arrange — an outer agent invokes a nested agent from inside a UseAIContextProviders provider;
        // the outer call has ToolMode = Auto while the nested agent configures agent-level ToolMode = None.
        List<ChatOptions?> innerSummarizerOptions = [];
        Mock<IChatClient> innerSummarizerClient = new();
        innerSummarizerClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync((IEnumerable<ChatMessage> _, ChatOptions? options, CancellationToken _) =>
            {
                innerSummarizerOptions.Add(options?.Clone());
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, "Nested summary.")]);
            });

        int innerCalls = 0;
        Mock<IChatClient> innerLeafClient = new();
        innerLeafClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(() => new ChatResponse([new ChatMessage(ChatRole.Assistant, $"InnerA{++innerCalls}")]));

        SummarizationCompactionStrategy innerStrategy = new(
            innerSummarizerClient.Object,
            CompactionTriggers.GroupsExceed(4),
            minimumPreservedGroups: 1,
            target: _ => false)
        {
            PreservePromptCachePrefix = true,
        };

        ChatClientAgent innerAgent = new(innerLeafClient.Object, new ChatClientAgentOptions
        {
            ChatOptions = new()
            {
                Instructions = "Inner instructions",
                Tools = [new HostedWebSearchTool()],
                ToolMode = ChatToolMode.None,
            },
            AIContextProviders = [new CompactionProvider(innerStrategy)],
        });
        AgentSession innerSession = await innerAgent.CreateSessionAsync();

        // Seed 2 turns on the nested agent so its next call (invoked inside the outer provider) triggers compaction.
        await innerAgent.RunAsync("InnerQ1", innerSession);
        await innerAgent.RunAsync("InnerQ2", innerSession);

        Mock<IChatClient> outerLeafClient = new();
        outerLeafClient.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(new ChatResponse([new ChatMessage(ChatRole.Assistant, "OuterA1")]));

        IChatClient outerClient = outerLeafClient.Object
            .AsBuilder()
            .ConfigureOptions(options => options.ToolMode = ChatToolMode.Auto)
            .UseAIContextProviders(new NestedAgentInvokingContextProvider(innerAgent, innerSession))
            .Build();

        ChatClientAgent outerAgent = new(outerClient);

        // Act — outer agent runs with ToolMode.Auto and its provider invokes innerAgent (triggering compaction)
        await outerAgent.RunAsync("OuterQ1");

        // Assert — nested agent's summarization preserves its own ToolMode.None instead of inheriting outer ToolMode.Auto
        Assert.Single(innerSummarizerOptions);
        Assert.NotNull(innerSummarizerOptions[0]);
        Assert.IsType<NoneChatToolMode>(innerSummarizerOptions[0]!.ToolMode);
    }

    private sealed class NestedAgentInvokingContextProvider(AIAgent nestedAgent, AgentSession nestedSession) : AIContextProvider
    {
        protected override async ValueTask<AIContext> InvokingCoreAsync(InvokingContext context, CancellationToken cancellationToken = default)
        {
            await nestedAgent.RunAsync("InnerQ3", nestedSession, cancellationToken: cancellationToken);
            return context.AIContext;
        }
    }

    private static async Task RunAgentAsync(AIAgent agent, IEnumerable<ChatMessage> messages, AgentSession session, bool streaming)
    {
        if (streaming)
        {
            await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync(messages, session))
            {
                // Intentionally ignore individual streaming updates while draining the run to completion.
            }
        }
        else
        {
            await agent.RunAsync(messages, session);
        }
    }

    private static async IAsyncEnumerable<ChatResponseUpdate> ToAsyncEnumerableAsync(params ChatResponseUpdate[] updates)
    {
        foreach (ChatResponseUpdate update in updates)
        {
            yield return update;
        }

        await Task.CompletedTask;
    }

    #endregion
}
