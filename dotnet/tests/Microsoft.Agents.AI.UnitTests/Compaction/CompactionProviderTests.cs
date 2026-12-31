// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Compaction;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Moq;

namespace Microsoft.Agents.AI.UnitTests.Compaction;

/// <summary>
/// Contains tests for the <see cref="CompactionProvider"/> class.
/// </summary>
public sealed class CompactionProviderTests
{
    [Fact]
    public void ConstructorThrowsOnNullStrategy()
    {
        Assert.Throws<ArgumentNullException>(() => new CompactionProvider(null!));
    }

    [Fact]
    public void StateKeysReturnsExpectedKey()
    {
        // Arrange
        TruncationCompactionStrategy strategy = new(CompactionTriggers.TokensExceed(100000));
        CompactionProvider provider = new(strategy);

        // Act & Assert — default state key is the strategy type name
        Assert.Single(provider.StateKeys);
        Assert.Equal(nameof(TruncationCompactionStrategy), provider.StateKeys[0]);
    }

    [Fact]
    public void StateKeysAreStableAcrossEquivalentInstances()
    {
        // Arrange — two providers with equivalent (but distinct) strategies
        CompactionProvider provider1 = new(new TruncationCompactionStrategy(CompactionTriggers.TokensExceed(100000)));
        CompactionProvider provider2 = new(new TruncationCompactionStrategy(CompactionTriggers.TokensExceed(100000)));

        // Act & Assert — default keys must be identical for session state stability
        Assert.Equal(provider1.StateKeys[0], provider2.StateKeys[0]);
    }

    [Fact]
    public void StateKeysReturnsCustomKeyWhenProvided()
    {
        // Arrange
        TruncationCompactionStrategy strategy = new(CompactionTriggers.TokensExceed(100000));
        CompactionProvider provider = new(strategy, stateKey: "my-custom-key");

        // Act & Assert
        Assert.Single(provider.StateKeys);
        Assert.Equal("my-custom-key", provider.StateKeys[0]);
    }

    [Fact]
    public async Task InvokingAsyncNoSessionPassesThroughAsync()
    {
        // Arrange — no session → passthrough
        TruncationCompactionStrategy strategy = new(CompactionTriggers.TokensExceed(100000));
        CompactionProvider provider = new(strategy);

        Mock<AIAgent> mockAgent = new() { CallBase = true };
        List<ChatMessage> messages =
        [
            new ChatMessage(ChatRole.User, "Hello"),
        ];

        AIContextProvider.InvokingContext context = new(
            mockAgent.Object,
            session: null,
            new AIContext { Messages = messages });

        // Act
        AIContext result = await provider.InvokingAsync(context);

        // Assert — original context returned unchanged
        Assert.Same(messages, result.Messages);
    }

    [Fact]
    public async Task InvokingAsyncNullMessagesPassesThroughAsync()
    {
        // Arrange — messages is null → passthrough
        TruncationCompactionStrategy strategy = new(CompactionTriggers.TokensExceed(100000));
        CompactionProvider provider = new(strategy);

        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();
        AIContextProvider.InvokingContext context = new(
            mockAgent.Object,
            session,
            new AIContext { Messages = null });

        // Act
        AIContext result = await provider.InvokingAsync(context);

        // Assert — original context returned unchanged
        Assert.Null(result.Messages);
    }

    [Fact]
    public async Task InvokingAsyncAppliesCompactionWhenTriggeredAsync()
    {
        // Arrange — strategy that always triggers and keeps only 1 group
        TruncationCompactionStrategy strategy = new(_ => true, minimumPreservedGroups: 1);
        CompactionProvider provider = new(strategy);

        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();
        List<ChatMessage> messages =
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ];

        AIContextProvider.InvokingContext context = new(
            mockAgent.Object,
            session,
            new AIContext { Messages = messages });

        // Act
        AIContext result = await provider.InvokingAsync(context);

        // Assert — compaction should have reduced the message count
        Assert.NotNull(result.Messages);
        List<ChatMessage> resultList = [.. result.Messages!];
        Assert.True(resultList.Count < messages.Count);
    }

    [Theory]
    [InlineData(null, true)]
    [InlineData("", true)]
    [InlineData(" ", true)]
    [InlineData(PerServiceCallChatHistoryPersistingChatClient.LocalHistoryConversationId, true)]
    [InlineData("remote-conversation-id", false)]
    public async Task InvokingAsyncCompactsOnlyLocallyManagedHistoryAsync(string? conversationId, bool shouldCompact)
    {
        // Arrange
        TruncationCompactionStrategy strategy = new(CompactionTriggers.Always, minimumPreservedGroups: 1);
        CompactionProvider provider = new(strategy);
        Mock<AIAgent> mockAgent = new() { CallBase = true };
        ChatClientAgentSession session = new(conversationId);
        List<ChatMessage> messages =
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ];
        AIContextProvider.InvokingContext context = new(
            mockAgent.Object,
            session,
            new AIContext { Messages = messages });

        // Act
        AIContext result = await provider.InvokingAsync(context);

        // Assert
        Assert.NotNull(result.Messages);
        if (shouldCompact)
        {
            Assert.Same(messages[2], Assert.Single(result.Messages));
        }
        else
        {
            Assert.Same(context.AIContext, result);
            Assert.Same(messages, result.Messages);
        }
    }

    [Fact]
    public async Task InvokingAsyncNoCompactionNeededReturnsOriginalMessagesAsync()
    {
        // Arrange — trigger never fires → no compaction
        TruncationCompactionStrategy strategy = new(CompactionTriggers.TokensExceed(100000));
        CompactionProvider provider = new(strategy);

        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();
        List<ChatMessage> messages =
        [
            new ChatMessage(ChatRole.User, "Hello"),
        ];

        AIContextProvider.InvokingContext context = new(
            mockAgent.Object,
            session,
            new AIContext { Messages = messages });

        // Act
        AIContext result = await provider.InvokingAsync(context);

        // Assert — original messages passed through
        Assert.NotNull(result.Messages);
        List<ChatMessage> resultList = [.. result.Messages!];
        Assert.Single(resultList);
        Assert.Equal("Hello", resultList[0].Text);
    }

    [Fact]
    public async Task InvokingAsyncPreservesInstructionsAndToolsAsync()
    {
        // Arrange
        TruncationCompactionStrategy strategy = new(CompactionTriggers.TokensExceed(100000));
        CompactionProvider provider = new(strategy);

        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();
        List<ChatMessage> messages = [new ChatMessage(ChatRole.User, "Hello")];
        AITool[] tools = [AIFunctionFactory.Create(() => "tool", "MyTool")];

        AIContextProvider.InvokingContext context = new(
            mockAgent.Object,
            session,
            new AIContext
            {
                Instructions = "Be helpful",
                Messages = messages,
                Tools = tools
            });

        // Act
        AIContext result = await provider.InvokingAsync(context);

        // Assert — instructions and tools are preserved
        Assert.Equal("Be helpful", result.Instructions);
        Assert.Same(tools, result.Tools);
    }

    [Fact]
    public async Task InvokingAsyncWithExistingIndexUpdatesAsync()
    {
        // Arrange — call twice to exercise the "existing index" path
        TruncationCompactionStrategy strategy = new(_ => true, minimumPreservedGroups: 1);
        CompactionProvider provider = new(strategy);

        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();

        List<ChatMessage> messages1 =
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ];

        AIContextProvider.InvokingContext context1 = new(
            mockAgent.Object,
            session,
            new AIContext { Messages = messages1 });

        // First call — initializes state
        await provider.InvokingAsync(context1);

        List<ChatMessage> messages2 =
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
            new ChatMessage(ChatRole.Assistant, "A2"),
            new ChatMessage(ChatRole.User, "Q3"),
        ];

        AIContextProvider.InvokingContext context2 = new(
            mockAgent.Object,
            session,
            new AIContext { Messages = messages2 });

        // Act — second call exercises the update path
        AIContext result = await provider.InvokingAsync(context2);

        // Assert
        Assert.NotNull(result.Messages);
    }

    [Fact]
    public async Task InvokingAsyncWithNonListEnumerableCreatesListCopyAsync()
    {
        // Arrange — pass IEnumerable (not List<ChatMessage>) to exercise the list copy branch
        TruncationCompactionStrategy strategy = new(CompactionTriggers.TokensExceed(100000));
        CompactionProvider provider = new(strategy);

        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();

        // Use an IEnumerable (not a List) to trigger the copy path
        IEnumerable<ChatMessage> messages = [new ChatMessage(ChatRole.User, "Hello")];

        AIContextProvider.InvokingContext context = new(
            mockAgent.Object,
            session,
            new AIContext { Messages = messages });

        // Act
        AIContext result = await provider.InvokingAsync(context);

        // Assert
        Assert.NotNull(result.Messages);
        List<ChatMessage> resultList = [.. result.Messages!];
        Assert.Single(resultList);
        Assert.Equal("Hello", resultList[0].Text);
    }

    [Fact]
    public async Task CompactAsyncThrowsOnNullStrategyAsync()
    {
        List<ChatMessage> messages = [new ChatMessage(ChatRole.User, "Hello")];

        await Assert.ThrowsAsync<ArgumentNullException>(() => CompactionProvider.CompactAsync(null!, messages));
    }

    [Fact]
    public async Task CompactAsyncReturnsAllMessagesWhenTriggerDoesNotFireAsync()
    {
        // Arrange — trigger never fires → no compaction
        TruncationCompactionStrategy strategy = new(CompactionTriggers.TokensExceed(100000));
        List<ChatMessage> messages =
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ];

        // Act
        IEnumerable<ChatMessage> result = await CompactionProvider.CompactAsync(strategy, messages);

        // Assert — all messages preserved
        List<ChatMessage> resultList = [.. result];
        Assert.Equal(messages.Count, resultList.Count);
        Assert.Equal("Q1", resultList[0].Text);
        Assert.Equal("A1", resultList[1].Text);
        Assert.Equal("Q2", resultList[2].Text);
    }

    [Fact]
    public async Task CompactAsyncReducesMessagesWhenTriggeredAsync()
    {
        // Arrange — strategy that always triggers and keeps only 1 group
        TruncationCompactionStrategy strategy = new(CompactionTriggers.Always, minimumPreservedGroups: 1);
        List<ChatMessage> messages =
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, "A1"),
            new ChatMessage(ChatRole.User, "Q2"),
        ];

        // Act
        IEnumerable<ChatMessage> result = await CompactionProvider.CompactAsync(strategy, messages);

        // Assert — compaction should have reduced the message count
        List<ChatMessage> resultList = [.. result];
        Assert.True(resultList.Count < messages.Count);
    }

    [Fact]
    public async Task CompactAsyncHandlesEmptyMessageListAsync()
    {
        // Arrange
        TruncationCompactionStrategy strategy = new(CompactionTriggers.Always, minimumPreservedGroups: 1);
        List<ChatMessage> messages = [];

        // Act
        IEnumerable<ChatMessage> result = await CompactionProvider.CompactAsync(strategy, messages);

        // Assert
        Assert.Empty(result);
    }

    [Fact]
    public async Task CompactAsyncWorksWithNonListEnumerableAsync()
    {
        // Arrange — IEnumerable (not a List<ChatMessage>) to exercise the list copy branch
        TruncationCompactionStrategy strategy = new(CompactionTriggers.TokensExceed(100000));
        IEnumerable<ChatMessage> messages = [new ChatMessage(ChatRole.User, "Hello")];

        // Act
        IEnumerable<ChatMessage> result = await CompactionProvider.CompactAsync(strategy, messages);

        // Assert
        List<ChatMessage> resultList = [.. result];
        Assert.Single(resultList);
        Assert.Equal("Hello", resultList[0].Text);
    }

    [Fact]
    public void CompactionStateAssignment()
    {
        // Arrange
        CompactionProvider.State state = new();

        // Assert
        Assert.NotNull(state.MessageGroups);
        Assert.Empty(state.MessageGroups);

        // Act
        state.MessageGroups = [new CompactionMessageGroup(CompactionGroupKind.User, [], 0, 0, 0)];

        // Assert
        Assert.Single(state.MessageGroups);
    }

    [Fact]
    public async Task InvokingAsyncMarksOnlyPreviouslySeenMessagesAsChatHistoryAsync()
    {
        // Arrange — no-compaction strategy so we can observe marking behavior only
        TruncationCompactionStrategy strategy = new(CompactionTriggers.TokensExceed(100000));
        CompactionProvider provider = new(strategy);

        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();

        // --- First invocation: [Q1, A1, Q2] ---
        ChatMessage q1 = new(ChatRole.User, "Q1");
        ChatMessage a1 = new(ChatRole.Assistant, "A1");
        ChatMessage q2 = new(ChatRole.User, "Q2");

        AIContextProvider.InvokingContext context1 = new(
            mockAgent.Object,
            session,
            new AIContext { Messages = new List<ChatMessage> { q1, a1, q2 } });

        AIContext result1 = await provider.InvokingAsync(context1);

        // Assert — on first invocation, no messages should be marked as ChatHistory
        List<ChatMessage> resultList1 = [.. result1.Messages!];
        Assert.Equal(3, resultList1.Count);
        foreach (ChatMessage message in resultList1)
        {
            Assert.NotEqual(AgentRequestMessageSourceType.ChatHistory, message.GetAgentRequestMessageSourceType());
        }

        // --- Second invocation: [Q1, A1, Q2, A2, Q3] ---
        ChatMessage a2 = new(ChatRole.Assistant, "A2");
        ChatMessage q3 = new(ChatRole.User, "Q3");

        AIContextProvider.InvokingContext context2 = new(
            mockAgent.Object,
            session,
            new AIContext { Messages = new List<ChatMessage> { q1, a1, q2, a2, q3 } });

        AIContext result2 = await provider.InvokingAsync(context2);

        // Assert — messages from the first invocation should be marked as ChatHistory,
        // while new messages should not.
        List<ChatMessage> resultList2 = [.. result2.Messages!];
        Assert.Equal(5, resultList2.Count);

        // Q1, A1, Q2 were already in the provider state — they should be ChatHistory
        Assert.Equal(AgentRequestMessageSourceType.ChatHistory, resultList2[0].GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.ChatHistory, resultList2[1].GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.ChatHistory, resultList2[2].GetAgentRequestMessageSourceType());

        // A2, Q3 are new to the provider — they should NOT be ChatHistory
        Assert.NotEqual(AgentRequestMessageSourceType.ChatHistory, resultList2[3].GetAgentRequestMessageSourceType());
        Assert.NotEqual(AgentRequestMessageSourceType.ChatHistory, resultList2[4].GetAgentRequestMessageSourceType());

        // --- Third invocation: [Q1, A1, Q2, A2, Q3, A3, Q4] ---
        ChatMessage a3 = new(ChatRole.Assistant, "A3");
        ChatMessage q4 = new(ChatRole.User, "Q4");

        AIContextProvider.InvokingContext context3 = new(
            mockAgent.Object,
            session,
            new AIContext { Messages = new List<ChatMessage> { q1, a1, q2, a2, q3, a3, q4 } });

        AIContext result3 = await provider.InvokingAsync(context3);

        // Assert — all previously seen messages should be ChatHistory, only brand-new ones should not
        List<ChatMessage> resultList3 = [.. result3.Messages!];
        Assert.Equal(7, resultList3.Count);

        // Q1, A1, Q2, A2, Q3 were already in the provider state — they should be ChatHistory
        for (int i = 0; i < 5; i++)
        {
            Assert.Equal(AgentRequestMessageSourceType.ChatHistory, resultList3[i].GetAgentRequestMessageSourceType());
        }

        // A3, Q4 are new — they should NOT be ChatHistory
        Assert.NotEqual(AgentRequestMessageSourceType.ChatHistory, resultList3[5].GetAgentRequestMessageSourceType());
        Assert.NotEqual(AgentRequestMessageSourceType.ChatHistory, resultList3[6].GetAgentRequestMessageSourceType());
    }

    [Theory]
    [InlineData(null)]
    [InlineData("msg-tool-1")]
    public async Task InvokingAsyncMarksDerivedReplacementMessagesFromChatHistoryRegardlessOfMessageIdAsync(string? toolMessageId)
    {
        // Arrange — strategy replaces a previously persisted ChatHistory ToolCall group with a derived
        // ToolCall group whose cloned messages do not carry _attribution yet.
        StructurePreservingTestStrategy strategy = new(stripAttributionOnClone: true);
        CompactionProvider provider = new(strategy);

        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();

        ChatMessage user = new ChatMessage(ChatRole.User, "Search docs")
            .WithAgentRequestMessageSource(AgentRequestMessageSourceType.ChatHistory, "History");
        ChatMessage assistantCall = new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search_docs")])
            .WithAgentRequestMessageSource(AgentRequestMessageSourceType.ChatHistory, "History");
        ChatMessage originalToolResult = new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", new string('x', 400))])
        {
            MessageId = toolMessageId,
        }.WithAgentRequestMessageSource(AgentRequestMessageSourceType.ChatHistory, "History");

        AIContextProvider.InvokingContext context = new(
            mockAgent.Object,
            session,
            new AIContext { Messages = new List<ChatMessage> { user, assistantCall, originalToolResult } });

        // Act
        AIContext result = await provider.InvokingAsync(context);

        // Assert — derived replacement messages from ChatHistory are stamped ChatHistory regardless of MessageId
        List<ChatMessage> resultList = [.. result.Messages!];
        Assert.Equal(3, resultList.Count);
        Assert.Equal(AgentRequestMessageSourceType.ChatHistory, resultList[0].GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.ChatHistory, resultList[1].GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.ChatHistory, resultList[2].GetAgentRequestMessageSourceType());
    }

    [Fact]
    public async Task InvokingAsyncPreservesExternalSourceForNewlySuppliedToolExchangeUntilNextTurnAsync()
    {
        // Arrange — agent-level scenario where caller passes brand-new External [User, Call, Result]
        StructurePreservingTestStrategy strategy = new();
        CompactionProvider provider = new(strategy);

        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();

        ChatMessage user = new(ChatRole.User, "Search docs");
        ChatMessage assistantCall = new(ChatRole.Assistant, [new FunctionCallContent("c1", "search_docs")]);
        ChatMessage originalToolResult = new(ChatRole.Tool, [new FunctionResultContent("c1", new string('x', 400))]);

        // Act — Turn 1: brand-new External tool exchange is reduced
        AIContext turn1Result = await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext { Messages = new List<ChatMessage> { user, assistantCall, originalToolResult } }));

        // Assert — Turn 1 keeps External attribution so end-of-run ChatHistoryProvider does not silently drop it
        List<ChatMessage> turn1Messages = [.. turn1Result.Messages!];
        Assert.Equal(3, turn1Messages.Count);
        Assert.Equal(AgentRequestMessageSourceType.External, turn1Messages[0].GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.External, turn1Messages[1].GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.External, turn1Messages[2].GetAgentRequestMessageSourceType());

        // Act — Turn 2: subsequent invocation marks previously seen derived messages as ChatHistory
        AIContext turn2Result = await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext
            {
                Messages = new List<ChatMessage>
                {
                    user,
                    assistantCall,
                    originalToolResult,
                    new(ChatRole.Assistant, "Answer."),
                    new(ChatRole.User, "Follow-up"),
                },
            }));

        // Assert — Turn 2 marks prior derived exchange as ChatHistory so it is never persisted twice
        List<ChatMessage> turn2Messages = [.. turn2Result.Messages!];
        Assert.Equal(5, turn2Messages.Count);
        Assert.Equal(AgentRequestMessageSourceType.ChatHistory, turn2Messages[0].GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.ChatHistory, turn2Messages[1].GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.ChatHistory, turn2Messages[2].GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.External, turn2Messages[3].GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.External, turn2Messages[4].GetAgentRequestMessageSourceType());
    }

    [Fact]
    public async Task InvokingAsyncPreservesExternalSourceAcrossTwoStageReductionChainOnFirstTurnAsync()
    {
        // Arrange — two reduction stages run in one pipeline on a brand-new External tool exchange
        ToolResultReductionCompactionStrategy stage1 = new(
            (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult("stage-1-result")),
            CompactionTriggers.Always);
        ToolResultReductionCompactionStrategy stage2 = new(
            (context, _) => new ValueTask<FunctionResultContent?>(context.CreateReducedResult("stage-2-result")),
            CompactionTriggers.Always);
        PipelineCompactionStrategy pipeline = new(stage1, stage2);
        CompactionProvider provider = new(pipeline);

        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();

        List<ChatMessage> messages =
        [
            new ChatMessage(ChatRole.User, "Search"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", "original-large-payload")]),
        ];

        // Act — Turn 1 runs Stage 1 then Stage 2
        AIContext result = await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext { Messages = messages }));

        // Assert — final Stage 2 replacement still carries External source on Turn 1 so history storage persists it
        List<ChatMessage> resultList = [.. result.Messages!];
        Assert.Equal(3, resultList.Count);
        Assert.Equal("stage-2-result", ((FunctionResultContent)resultList[2].Contents[0]).Result);
        Assert.Equal(AgentRequestMessageSourceType.External, resultList[1].GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.External, resultList[2].GetAgentRequestMessageSourceType());
    }

    [Fact]
    public async Task InvokingAsyncDoesNotMutateCallerAdditionalPropertiesAcrossPassesAsync()
    {
        // Arrange — caller messages carry pre-existing AdditionalProperties (exposes shallow ChatMessage.Clone leak)
        StructurePreservingTestStrategy strategy = new();
        CompactionProvider provider = new(strategy);
        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();

        ChatMessage user = new(ChatRole.User, "Search docs")
        {
            AdditionalProperties = new AdditionalPropertiesDictionary { ["traceId"] = "trace-1" },
        };
        ChatMessage assistantCall = new(ChatRole.Assistant, [new FunctionCallContent("c1", "search_docs")])
        {
            AdditionalProperties = new AdditionalPropertiesDictionary { ["traceId"] = "trace-2" },
        };
        ChatMessage toolResult = new(ChatRole.Tool, [new FunctionResultContent("c1", new string('x', 400))])
        {
            AdditionalProperties = new AdditionalPropertiesDictionary { ["traceId"] = "trace-3" },
        };

        // Act — Pass 1 (opening user message), then Pass 2 (in-run tool call + result before end-of-run persistence)
        await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext { Messages = new List<ChatMessage> { user } }));

        await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext { Messages = new List<ChatMessage> { user, assistantCall, toolResult } }));

        // Assert — caller-owned message AdditionalProperties were NEVER mutated to ChatHistory
        Assert.Equal(AgentRequestMessageSourceType.External, user.GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.External, assistantCall.GetAgentRequestMessageSourceType());
        Assert.Equal(AgentRequestMessageSourceType.External, toolResult.GetAgentRequestMessageSourceType());
        Assert.Equal("trace-1", user.AdditionalProperties["traceId"]);
        Assert.Equal("trace-2", assistantCall.AdditionalProperties["traceId"]);
        Assert.Equal("trace-3", toolResult.AdditionalProperties["traceId"]);
    }

    [Fact]
    public async Task InvokingAsyncPreservesSessionStateWhenStrategyThrowsMidCompactionAsync()
    {
        // Arrange — Pass 1 seeds session state with two tool exchanges without compacting.
        // Pass 2 replaces the first tool group and throws on the second.
        bool shouldThrowOnSecondGroup = false;
        bool shouldCompact = false;
        ThrowOnSecondToolGroupTestStrategy strategy = new(() => shouldCompact, () => shouldThrowOnSecondGroup);
        CompactionProvider provider = new(strategy);
        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();

        List<ChatMessage> conversation =
        [
            new ChatMessage(ChatRole.User, "Q1"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", "RESULT-1")]),
            new ChatMessage(ChatRole.User, "Q2"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c2", "search")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c2", "RESULT-2")]),
        ];

        // Pass 1: store groups in session state (no compaction)
        await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext { Messages = conversation }));

        // Pass 2: groups are now attributed as ChatHistory in session state (still no compaction)
        List<ChatMessage> withFollowUp = [.. conversation, new ChatMessage(ChatRole.User, "Q3")];
        await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext { Messages = withFollowUp }));

        // Pass 3: enable compaction and fail after replacing c1 on already-attributed groups
        shouldCompact = true;
        shouldThrowOnSecondGroup = true;
        await Assert.ThrowsAsync<InvalidOperationException>(() => provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext { Messages = withFollowUp })).AsTask());

        // Act — Pass 4: retry without compaction; c1 must NOT have been erased from session state
        shouldCompact = false;
        shouldThrowOnSecondGroup = false;
        AIContext retryResult = await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext { Messages = withFollowUp }));

        // Assert — all 7 original messages (including c1 call + RESULT-1) remain intact
        List<ChatMessage> retryMessages = [.. retryResult.Messages!];
        Assert.Equal(7, retryMessages.Count);
        Assert.Contains(retryMessages, m => m.Role == ChatRole.Tool && Equals(((FunctionResultContent)m.Contents[0]).Result, "RESULT-1"));
        Assert.Contains(retryMessages, m => m.Role == ChatRole.Tool && Equals(((FunctionResultContent)m.Contents[0]).Result, "RESULT-2"));
    }

    [Fact]
    public async Task InvokingAsyncLogsAppliedWhenTokensShrinkWithUnchangedMessageCountAsync()
    {
        // Arrange — structure-preserving strategy shrinks tokens without changing message count (3 -> 3)
        StructurePreservingTestStrategy strategy = new();
        CapturingLoggerProvider loggerProvider = new();
        using ILoggerFactory loggerFactory = LoggerFactory.Create(builder =>
        {
            builder.SetMinimumLevel(LogLevel.Debug);
            builder.AddProvider(loggerProvider);
        });
        CompactionProvider provider = new(strategy, loggerFactory: loggerFactory);

        Mock<AIAgent> mockAgent = new() { CallBase = true };
        TestAgentSession session = new();

        List<ChatMessage> messages =
        [
            new ChatMessage(ChatRole.User, "Search docs"),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("c1", "search_docs")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("c1", new string('x', 400))]),
        ];

        AIContextProvider.InvokingContext context = new(
            mockAgent.Object,
            session,
            new AIContext { Messages = messages });

        // Act
        await provider.InvokingAsync(context);

        // Assert — CompactionProvider logs applied compaction even though message count stayed 3 -> 3
        Assert.Contains(
            loggerProvider.Messages,
            m => m.Contains("CompactionProvider compaction applied:", StringComparison.Ordinal) &&
                 m.Contains("tokens", StringComparison.OrdinalIgnoreCase));
    }

    [Fact]
    public async Task InvokingAsyncPreservesDerivedGroupsAcrossSessionSerializationRoundTripAsync()
    {
        // Arrange — serialize and deserialize a ChatClientAgentSession under reflection-disabled JSON
        StructurePreservingTestStrategy strategy = new();
        CompactionProvider provider = new(strategy);
        Mock<AIAgent> mockAgent = new() { CallBase = true };
        ChatClientAgentSession session = new();

        ChatMessage user1 = new(ChatRole.User, "Search docs");
        ChatMessage assistantCall = new(ChatRole.Assistant, [new FunctionCallContent("c1", "search_docs")]);
        ChatMessage originalToolResult = new(ChatRole.Tool, [new FunctionResultContent("c1", new string('x', 400))])
        {
            MessageId = "tool-msg-1",
        };

        await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            session,
            new AIContext { Messages = new List<ChatMessage> { user1, assistantCall, originalToolResult } }));
        Assert.Equal(1, strategy.ReplaceCount);

        // Act — round-trip session state through JSON and invoke with an appended follow-up turn
        JsonElement serialized = session.Serialize();
        ChatClientAgentSession restoredSession = ChatClientAgentSession.Deserialize(serialized);

        List<ChatMessage> nextTurnMessages =
        [
            user1,
            assistantCall,
            originalToolResult,
            new ChatMessage(ChatRole.Assistant, "Answer."),
            new ChatMessage(ChatRole.User, "Follow-up"),
        ];

        AIContext result = await provider.InvokingAsync(new AIContextProvider.InvokingContext(
            mockAgent.Object,
            restoredSession,
            new AIContext { Messages = nextTurnMessages }));

        // Assert — incremental update preserved the derived replacement without rebuilding or re-reducing
        Assert.Equal(1, strategy.ReplaceCount);
        List<ChatMessage> resultList = [.. result.Messages!];
        Assert.Equal(5, resultList.Count);
        Assert.Equal("ok", ((FunctionResultContent)resultList[2].Contents[0]).Result?.ToString());
    }

    private sealed class TestAgentSession : AgentSession;

    private sealed class StructurePreservingTestStrategy(bool stripAttributionOnClone = false) : CompactionStrategy(CompactionTriggers.Always)
    {
        public int ReplaceCount { get; private set; }

        protected override ValueTask<bool> CompactCoreAsync(CompactionMessageIndex index, ILogger logger, CancellationToken cancellationToken)
        {
            for (int i = 0; i < index.Groups.Count; i++)
            {
                CompactionMessageGroup group = index.Groups[i];
                if (!group.IsExcluded && !group.IsDerived && group.Kind == CompactionGroupKind.ToolCall)
                {
                    ChatMessage callClone = group.Messages[0].Clone();
                    callClone.AdditionalProperties = group.Messages[0].AdditionalProperties?.Clone();
                    ChatMessage toolClone = group.Messages[1].Clone();
                    toolClone.AdditionalProperties = group.Messages[1].AdditionalProperties?.Clone();
                    if (stripAttributionOnClone)
                    {
                        callClone.AdditionalProperties?.Remove(AgentRequestMessageSourceAttribution.AdditionalPropertiesKey);
                        toolClone.AdditionalProperties?.Remove(AgentRequestMessageSourceAttribution.AdditionalPropertiesKey);
                    }

                    FunctionResultContent originalResult = (FunctionResultContent)toolClone.Contents[0];
                    toolClone.Contents = [new FunctionResultContent(originalResult.CallId, "ok")];

                    index.ReplaceGroup(i, CompactionGroupKind.ToolCall, [callClone, toolClone], "Reduced");
                    this.ReplaceCount++;
                    return new ValueTask<bool>(true);
                }
            }

            return new ValueTask<bool>(false);
        }
    }

    private sealed class ThrowOnSecondToolGroupTestStrategy(Func<bool> shouldCompact, Func<bool> shouldThrowOnSecond)
        : CompactionStrategy(_ => shouldCompact())
    {
        protected override ValueTask<bool> CompactCoreAsync(CompactionMessageIndex index, ILogger logger, CancellationToken cancellationToken)
        {
            int seenToolGroups = 0;
            List<int> toolGroupIndices = [];
            for (int i = 0; i < index.Groups.Count; i++)
            {
                if (!index.Groups[i].IsExcluded && !index.Groups[i].IsDerived && index.Groups[i].Kind == CompactionGroupKind.ToolCall)
                {
                    toolGroupIndices.Add(i);
                }
            }

            foreach (int idx in toolGroupIndices.Select((originalIdx, offset) => originalIdx + offset))
            {
                seenToolGroups++;
                if (seenToolGroups == 2 && shouldThrowOnSecond())
                {
                    throw new InvalidOperationException("Simulated reducer failure on second group.");
                }

                CompactionMessageGroup group = index.Groups[idx];
                ChatMessage callClone = group.Messages[0].Clone();
                ChatMessage toolClone = group.Messages[1].Clone();
                FunctionResultContent originalResult = (FunctionResultContent)toolClone.Contents[0];
                toolClone.Contents = [new FunctionResultContent(originalResult.CallId, "reduced")];

                index.ReplaceGroup(idx, CompactionGroupKind.ToolCall, [callClone, toolClone], "Reduced");
            }

            return new ValueTask<bool>(seenToolGroups > 0);
        }
    }

    private sealed class CapturingLoggerProvider : ILoggerProvider
    {
        public List<string> Messages { get; } = [];

        public ILogger CreateLogger(string categoryName) => new CapturingLogger(this.Messages);

        public void Dispose()
        {
        }

        private sealed class CapturingLogger(List<string> messages) : ILogger
        {
            public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;

            public bool IsEnabled(LogLevel logLevel) => true;

            public void Log<TState>(LogLevel logLevel, EventId eventId, TState state, Exception? exception, Func<TState, Exception?, string> formatter)
                => messages.Add(formatter(state, exception));
        }
    }
}
