// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Compaction;
using Microsoft.Extensions.AI;
using Moq;
using Moq.Protected;
using Xunit.Sdk;

namespace Microsoft.Agents.AI.UnitTests;

/// <summary>
/// Contains unit tests that verify the chat history management functionality of the <see cref="ChatClientAgent"/> class,
/// e.g. that it correctly reads and updates chat history in any available <see cref="ChatHistoryProvider"/> or that
/// it uses conversation id correctly for service managed chat history.
/// </summary>
public class ChatClientAgent_ChatHistoryManagementTests
{
    #region ConversationId Tests

    /// <summary>
    /// Verify that RunAsync does not throw when providing a ConversationId via both AgentSession and
    /// via ChatOptions and the two are the same.
    /// </summary>
    [Fact]
    public async Task RunAsync_DoesNotThrow_WhenSpecifyingTwoSameConversationIdsAsync()
    {
        // Arrange
        var chatOptions = new ChatOptions { ConversationId = "ConvId" };
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.Is<ChatOptions>(opts => opts.ConversationId == "ConvId"),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]) { ConversationId = "ConvId" });

        ChatClientAgent agent = new(mockService.Object, options: new() { ChatOptions = new() { Instructions = "test instructions" } });

        ChatClientAgentSession? session = new() { ConversationId = "ConvId" };

        // Act & Assert
        var response = await agent.RunAsync([new(ChatRole.User, "test")], session, options: new ChatClientAgentRunOptions(chatOptions));
        Assert.NotNull(response);
    }

    /// <summary>
    /// Verify that RunAsync throws when providing a ConversationId via both AgentSession and
    /// via ChatOptions and the two are different.
    /// </summary>
    [Fact]
    public async Task RunAsync_Throws_WhenSpecifyingTwoDifferentConversationIdsAsync()
    {
        // Arrange
        var chatOptions = new ChatOptions { ConversationId = "ConvId" };
        Mock<IChatClient> mockService = new();

        ChatClientAgent agent = new(mockService.Object, options: new() { ChatOptions = new() { Instructions = "test instructions" } });

        ChatClientAgentSession? session = new() { ConversationId = "ThreadId" };

        // Act & Assert
        await Assert.ThrowsAsync<InvalidOperationException>(() => agent.RunAsync([new(ChatRole.User, "test")], session, options: new ChatClientAgentRunOptions(chatOptions)));
    }

    /// <summary>
    /// Verify that RunAsync clones the ChatOptions when providing a session with a ConversationId and a ChatOptions.
    /// </summary>
    [Fact]
    public async Task RunAsync_ClonesChatOptions_ToAddConversationIdAsync()
    {
        // Arrange
        var chatOptions = new ChatOptions { MaxOutputTokens = 100 };
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.Is<ChatOptions>(opts => opts.MaxOutputTokens == 100 && opts.ConversationId == "ConvId"),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]) { ConversationId = "ConvId" });

        ChatClientAgent agent = new(mockService.Object, options: new() { ChatOptions = new() { Instructions = "test instructions" } });

        ChatClientAgentSession? session = new() { ConversationId = "ConvId" };

        // Act
        await agent.RunAsync([new(ChatRole.User, "test")], session, options: new ChatClientAgentRunOptions(chatOptions));

        // Assert
        Assert.Null(chatOptions.ConversationId);
    }

    /// <summary>
    /// Verify that RunAsync throws if a session is provided that uses a conversation id already, but the service does not return one on invoke.
    /// </summary>
    [Fact]
    public async Task RunAsync_Throws_ForMissingConversationIdWithConversationIdSessionAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]));

        ChatClientAgent agent = new(mockService.Object, options: new() { ChatOptions = new() { Instructions = "test instructions" } });

        ChatClientAgentSession? session = new() { ConversationId = "ConvId" };

        // Act & Assert
        await Assert.ThrowsAsync<InvalidOperationException>(() => agent.RunAsync([new(ChatRole.User, "test")], session));
    }

    /// <summary>
    /// Verify that RunAsync sets the ConversationId on the session when the service returns one.
    /// </summary>
    [Fact]
    public async Task RunAsync_SetsConversationIdOnSession_WhenReturnedByChatClientAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]) { ConversationId = "ConvId" });
        ChatClientAgent agent = new(mockService.Object, options: new() { ChatOptions = new() { Instructions = "test instructions" } });
        ChatClientAgentSession? session = new();

        // Act
        await agent.RunAsync([new(ChatRole.User, "test")], session);

        // Assert
        Assert.Equal("ConvId", session.ConversationId);
    }

    #endregion

    #region ChatHistoryProvider Tests

    /// <summary>
    /// Verify that RunAsync uses the default InMemoryChatHistoryProvider when the chat client returns no conversation id.
    /// </summary>
    [Fact]
    public async Task RunAsync_UsesDefaultInMemoryChatHistoryProvider_WhenNoConversationIdReturnedByChatClientAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]));
        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
        });

        // Act
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        await agent.RunAsync([new(ChatRole.User, "test")], session);

        // Assert
        var inMemoryProvider = agent.ChatHistoryProvider as InMemoryChatHistoryProvider;
        Assert.NotNull(inMemoryProvider);
        var messages = inMemoryProvider.GetMessages(session!);
        Assert.Equal(2, messages.Count);
        Assert.Equal("test", messages[0].Text);
        Assert.Equal("response", messages[1].Text);
    }

    /// <summary>
    /// Verify that RunAsync uses the ChatHistoryProvider when the chat client returns no conversation id.
    /// </summary>
    [Fact]
    public async Task RunAsync_UsesChatHistoryProvider_WhenProvidedAndNoConversationIdReturnedByChatClientAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]));

        Mock<ChatHistoryProvider> mockChatHistoryProvider = new(null, null, null);
        mockChatHistoryProvider.SetupGet(p => p.StateKeys).Returns(["TestChatHistoryProvider"]);
        mockChatHistoryProvider
            .Protected()
            .Setup<ValueTask<IEnumerable<ChatMessage>>>("InvokingCoreAsync", ItExpr.IsAny<ChatHistoryProvider.InvokingContext>(), ItExpr.IsAny<CancellationToken>())
            .Returns((ChatHistoryProvider.InvokingContext ctx, CancellationToken _) =>
                new ValueTask<IEnumerable<ChatMessage>>(new List<ChatMessage> { new(ChatRole.User, "Existing Chat History") }.Concat(ctx.RequestMessages).ToList()));
        mockChatHistoryProvider
            .Protected()
            .Setup<ValueTask>("InvokedCoreAsync", ItExpr.IsAny<ChatHistoryProvider.InvokedContext>(), ItExpr.IsAny<CancellationToken>())
            .Returns(new ValueTask());

        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
            ChatHistoryProvider = mockChatHistoryProvider.Object
        });

        // Act
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        await agent.RunAsync([new(ChatRole.User, "test")], session);

        // Assert
        Assert.Same(mockChatHistoryProvider.Object, agent.ChatHistoryProvider);
        mockService.Verify(
            x => x.GetResponseAsync(
                It.Is<IEnumerable<ChatMessage>>(msgs => msgs.Count() == 2 && msgs.Any(m => m.Text == "Existing Chat History") && msgs.Any(m => m.Text == "test")),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()),
            Times.Once);
        mockChatHistoryProvider
            .Protected()
            .Verify<ValueTask<IEnumerable<ChatMessage>>>("InvokingCoreAsync", Times.Once(),
                ItExpr.Is<ChatHistoryProvider.InvokingContext>(x => x.RequestMessages.Count() == 1),
                ItExpr.IsAny<CancellationToken>());
        mockChatHistoryProvider
            .Protected()
            .Verify<ValueTask>("InvokedCoreAsync", Times.Once(),
                ItExpr.Is<ChatHistoryProvider.InvokedContext>(x => x.RequestMessages.Count() == 2 && x.ResponseMessages!.Count() == 1),
                ItExpr.IsAny<CancellationToken>());
    }

    /// <summary>
    /// Verify that RunAsync notifies the ChatHistoryProvider on failure.
    /// </summary>
    [Fact]
    public async Task RunAsync_NotifiesChatHistoryProvider_OnFailureAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).Throws(new InvalidOperationException("Test Error"));

        Mock<ChatHistoryProvider> mockChatHistoryProvider = new(null, null, null);
        mockChatHistoryProvider.SetupGet(p => p.StateKeys).Returns(["TestChatHistoryProvider"]);
        mockChatHistoryProvider
            .Protected()
            .Setup<ValueTask<IEnumerable<ChatMessage>>>("InvokingCoreAsync", ItExpr.IsAny<ChatHistoryProvider.InvokingContext>(), ItExpr.IsAny<CancellationToken>())
            .Returns((ChatHistoryProvider.InvokingContext ctx, CancellationToken _) =>
                new ValueTask<IEnumerable<ChatMessage>>(ctx.RequestMessages.ToList()));

        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
            ChatHistoryProvider = mockChatHistoryProvider.Object
        });

        // Act
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        await Assert.ThrowsAsync<InvalidOperationException>(() => agent.RunAsync([new(ChatRole.User, "test")], session));

        // Assert
        Assert.Same(mockChatHistoryProvider.Object, agent.ChatHistoryProvider);
        mockChatHistoryProvider
            .Protected()
            .Verify<ValueTask>("InvokedCoreAsync", Times.Once(),
                ItExpr.Is<ChatHistoryProvider.InvokedContext>(x => x.RequestMessages.Count() == 1 && x.ResponseMessages == null && x.InvokeException!.Message == "Test Error"),
                ItExpr.IsAny<CancellationToken>());
    }

    /// <summary>
    /// Verify that RunAsync throws when a ChatHistoryProvider is provided and the chat client returns a conversation id.
    /// </summary>
    [Fact]
    public async Task RunAsync_Throws_WhenChatHistoryProviderProvidedAndConversationIdReturnedByChatClientAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]) { ConversationId = "ConvId" });
        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
            ChatHistoryProvider = new InMemoryChatHistoryProvider()
        });

        // Act & Assert
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        InvalidOperationException exception = await Assert.ThrowsAsync<InvalidOperationException>(() => agent.RunAsync([new(ChatRole.User, "test")], session));
        Assert.Equal("Only ConversationId or ChatHistoryProvider may be used, but not both. The service returned a conversation id indicating server-side chat history management, but the agent has a ChatHistoryProvider configured.", exception.Message);
    }

    /// <summary>
    /// Verify that RunAsync clears the ChatHistoryProvider when ThrowOnChatHistoryProviderConflict is false
    /// and ClearOnChatHistoryProviderConflict is true.
    /// </summary>
    [Fact]
    public async Task RunAsync_ClearsChatHistoryProvider_WhenThrowDisabledAndClearEnabledAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]) { ConversationId = "ConvId" });
        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
            ChatHistoryProvider = new InMemoryChatHistoryProvider(),
            ThrowOnChatHistoryProviderConflict = false,
            ClearOnChatHistoryProviderConflict = true,
        });

        // Act
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        await agent.RunAsync([new(ChatRole.User, "test")], session);

        // Assert
        Assert.Null(agent.ChatHistoryProvider);
        Assert.Equal("ConvId", session!.ConversationId);
    }

    /// <summary>
    /// Verify that RunAsync does not throw and does not clear the ChatHistoryProvider when both
    /// ThrowOnChatHistoryProviderConflict and ClearOnChatHistoryProviderConflict are false.
    /// </summary>
    [Fact]
    public async Task RunAsync_KeepsChatHistoryProvider_WhenThrowAndClearDisabledAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]) { ConversationId = "ConvId" });
        var chatHistoryProvider = new InMemoryChatHistoryProvider();
        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
            ChatHistoryProvider = chatHistoryProvider,
            ThrowOnChatHistoryProviderConflict = false,
            ClearOnChatHistoryProviderConflict = false,
            WarnOnChatHistoryProviderConflict = false,
        });

        // Act
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        await agent.RunAsync([new(ChatRole.User, "test")], session);

        // Assert
        Assert.Same(chatHistoryProvider, agent.ChatHistoryProvider);
        Assert.Equal("ConvId", session!.ConversationId);
    }

    /// <summary>
    /// Verify that RunAsync still throws when ThrowOnChatHistoryProviderConflict is true
    /// even if ClearOnChatHistoryProviderConflict is also true (throw takes precedence).
    /// </summary>
    [Fact]
    public async Task RunAsync_Throws_WhenThrowEnabledRegardlessOfClearSettingAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]) { ConversationId = "ConvId" });
        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
            ChatHistoryProvider = new InMemoryChatHistoryProvider(),
            ThrowOnChatHistoryProviderConflict = true,
            ClearOnChatHistoryProviderConflict = true,
        });

        // Act & Assert
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        await Assert.ThrowsAsync<InvalidOperationException>(() => agent.RunAsync([new(ChatRole.User, "test")], session));
    }

    /// <summary>
    /// Verify that RunAsync does not throw when no ChatHistoryProvider is configured on options,
    /// even if the service returns a conversation id (default InMemoryChatHistoryProvider is used but not from options).
    /// </summary>
    [Fact]
    public async Task RunAsync_DoesNotThrow_WhenNoChatHistoryProviderInOptionsAndConversationIdReturnedAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]) { ConversationId = "ConvId" });
        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
        });

        // Act
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        await agent.RunAsync([new(ChatRole.User, "test")], session);

        // Assert - no exception, session gets the conversation id
        Assert.Equal("ConvId", session!.ConversationId);
    }

    /// <summary>
    /// Regression test for https://github.com/microsoft/agent-framework/issues/6120.
    /// When the service manages chat history server-side (returns a conversation id), the framework's
    /// default in-memory chat history provider must not persist the messages, even on the first turn.
    /// </summary>
    [Fact]
    public async Task RunAsync_DoesNotUseDefaultInMemoryChatHistoryProvider_WhenConversationIdReturnedAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]) { ConversationId = "ConvId" });
        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
        });

        // Act
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        await agent.RunAsync([new(ChatRole.User, "test")], session);

        // Assert
        Assert.Equal("ConvId", session!.ConversationId);
        var inMemoryProvider = Assert.IsType<InMemoryChatHistoryProvider>(agent.ChatHistoryProvider);
        Assert.Empty(inMemoryProvider.GetMessages(session));
    }

    /// <summary>
    /// Regression test for https://github.com/microsoft/agent-framework/issues/6120.
    /// The streaming path must also refrain from populating the default in-memory chat history provider
    /// when the service returns a conversation id.
    /// </summary>
    [Fact]
    public async Task RunStreamingAsync_DoesNotUseDefaultInMemoryChatHistoryProvider_WhenConversationIdReturnedAsync()
    {
        // Arrange
        ChatResponseUpdate[] returnUpdates =
            [
                new ChatResponseUpdate(role: ChatRole.Assistant, content: "response") { ConversationId = "ConvId" },
            ];
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).Returns(returnUpdates.ToAsyncEnumerable());
        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
        });

        // Act
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        await foreach (var _ in agent.RunStreamingAsync([new(ChatRole.User, "test")], session))
        {
        }

        // Assert
        Assert.Equal("ConvId", session!.ConversationId);
        var inMemoryProvider = Assert.IsType<InMemoryChatHistoryProvider>(agent.ChatHistoryProvider);
        Assert.Empty(inMemoryProvider.GetMessages(session));
    }

    /// <summary>
    /// Regression test for https://github.com/microsoft/agent-framework/issues/6120.
    /// Across multiple turns backed by service-stored history, the default in-memory chat history provider
    /// is never populated and prior turns are not replayed to the service (the service owns the history).
    /// </summary>
    [Fact]
    public async Task RunAsync_MultiTurnServiceStoredHistory_DoesNotPopulateDefaultInMemoryProviderAsync()
    {
        // Arrange
        var capturedInputs = new List<List<ChatMessage>>();
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Returns<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken>((msgs, _, _) =>
            {
                capturedInputs.Add(msgs.ToList());
                return Task.FromResult(new ChatResponse([new(ChatRole.Assistant, "response")]) { ConversationId = "ConvId" });
            });
        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
        });

        // Act
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        await agent.RunAsync([new(ChatRole.User, "first")], session);
        await agent.RunAsync([new(ChatRole.User, "second")], session);

        // Assert
        Assert.Equal("ConvId", session!.ConversationId);
        var inMemoryProvider = Assert.IsType<InMemoryChatHistoryProvider>(agent.ChatHistoryProvider);
        Assert.Empty(inMemoryProvider.GetMessages(session));

        // The second turn should only send the new user message, since the service owns the history.
        Assert.Equal(2, capturedInputs.Count);
        Assert.Single(capturedInputs[1]);
        Assert.Equal("second", capturedInputs[1][0].Text);
    }

    /// <summary>
    /// When the service manages chat history server-side (returns a conversation id), an explicitly-configured
    /// chat history provider is disengaged just like the default provider, even when all conflict handling is
    /// disabled. This pins the uniform "service storage disengages any provider" semantics.
    /// </summary>
    [Fact]
    public async Task RunAsync_ExplicitChatHistoryProvider_Disengaged_WhenConflictHandlingDisabledAndConversationIdReturnedAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]) { ConversationId = "ConvId" });
        var chatHistoryProvider = new InMemoryChatHistoryProvider();
        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
            ChatHistoryProvider = chatHistoryProvider,
            ThrowOnChatHistoryProviderConflict = false,
            ClearOnChatHistoryProviderConflict = false,
            WarnOnChatHistoryProviderConflict = false,
        });

        // Act
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        await agent.RunAsync([new(ChatRole.User, "test")], session);

        // Assert — the provider reference is retained (conflict handling disabled), but it is not persisted to
        // because the service stores history.
        Assert.Equal("ConvId", session!.ConversationId);
        Assert.Same(chatHistoryProvider, agent.ChatHistoryProvider);
        Assert.Empty(chatHistoryProvider.GetMessages(session));
    }

    #endregion

    #region ChatHistoryProvider Override Tests

    /// <summary>A per-run local history override conflicts with an explicit service-managed conversation.</summary>
    [Fact]
    public async Task RunAsync_RejectsHistoryOverrideForServiceConversationAsync()
    {
        // Arrange
        Mock<IChatClient> client = new();
        ChatClientAgent agent = new(client.Object);
        var localHistory = new InMemoryChatHistoryProvider();
        var properties = new AdditionalPropertiesDictionary();
        properties.Add<ChatHistoryProvider>(localHistory);
        var options = new ChatClientAgentRunOptions(new ChatOptions { ConversationId = "service-conversation" })
        {
            AdditionalProperties = properties,
        };
        AgentSession session = await agent.CreateSessionAsync();

        // Act
        var error = await Assert.ThrowsAsync<InvalidOperationException>(() => agent.RunAsync("Hello", session, options));

        // Assert
        Assert.Contains("override ChatHistoryProvider", error.Message, StringComparison.Ordinal);
        Assert.Empty(localHistory.GetMessages(session));
        client.Verify(c => c.GetResponseAsync(It.IsAny<IEnumerable<ChatMessage>>(), It.IsAny<ChatOptions>(), It.IsAny<CancellationToken>()), Times.Never);
    }

    /// <summary>
    /// Tests that RunAsync uses an override ChatHistoryProvider provided via AdditionalProperties instead of the provider from a factory
    /// if one is supplied.
    /// </summary>
    [Fact]
    public async Task RunAsync_UsesOverrideChatHistoryProvider_WhenProvidedViaAdditionalPropertiesAsync()
    {
        // Arrange
        Mock<IChatClient> mockService = new();
        mockService.Setup(
            s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>())).ReturnsAsync(new ChatResponse([new(ChatRole.Assistant, "response")]));

        // Arrange a chat history provider to override the factory provided one.
        Mock<ChatHistoryProvider> mockOverrideChatHistoryProvider = new(null, null, null);
        mockOverrideChatHistoryProvider.SetupGet(p => p.StateKeys).Returns(["TestChatHistoryProvider"]);
        mockOverrideChatHistoryProvider
            .Protected()
            .Setup<ValueTask<IEnumerable<ChatMessage>>>("InvokingCoreAsync", ItExpr.IsAny<ChatHistoryProvider.InvokingContext>(), ItExpr.IsAny<CancellationToken>())
            .Returns((ChatHistoryProvider.InvokingContext ctx, CancellationToken _) =>
                new ValueTask<IEnumerable<ChatMessage>>(new List<ChatMessage> { new(ChatRole.User, "Existing Chat History") }.Concat(ctx.RequestMessages).ToList()));
        mockOverrideChatHistoryProvider
            .Protected()
            .Setup<ValueTask>("InvokedCoreAsync", ItExpr.IsAny<ChatHistoryProvider.InvokedContext>(), ItExpr.IsAny<CancellationToken>())
            .Returns(new ValueTask());

        // Arrange a chat history provider to provide to the agent at construction time.
        // This one shouldn't be used since it is being overridden.
        Mock<ChatHistoryProvider> mockAgentOptionsChatHistoryProvider = new(null, null, null);
        mockAgentOptionsChatHistoryProvider.SetupGet(p => p.StateKeys).Returns(["TestChatHistoryProvider"]);
        mockAgentOptionsChatHistoryProvider
            .Protected()
            .Setup<ValueTask<IEnumerable<ChatMessage>>>("InvokingCoreAsync", ItExpr.IsAny<ChatHistoryProvider.InvokingContext>(), ItExpr.IsAny<CancellationToken>())
            .ThrowsAsync(FailException.ForFailure("Base ChatHistoryProvider shouldn't be used."));
        mockAgentOptionsChatHistoryProvider
            .Protected()
            .Setup<ValueTask>("InvokedCoreAsync", ItExpr.IsAny<ChatHistoryProvider.InvokedContext>(), ItExpr.IsAny<CancellationToken>())
            .Throws(FailException.ForFailure("Base ChatHistoryProvider shouldn't be used."));

        ChatClientAgent agent = new(mockService.Object, options: new()
        {
            ChatOptions = new() { Instructions = "test instructions" },
            ChatHistoryProvider = mockAgentOptionsChatHistoryProvider.Object
        });

        // Act
        ChatClientAgentSession? session = await agent.CreateSessionAsync() as ChatClientAgentSession;
        AdditionalPropertiesDictionary additionalProperties = new();
        additionalProperties.Add(mockOverrideChatHistoryProvider.Object);
        await agent.RunAsync([new(ChatRole.User, "test")], session, options: new AgentRunOptions { AdditionalProperties = additionalProperties });

        // Assert
        Assert.Same(mockAgentOptionsChatHistoryProvider.Object, agent.ChatHistoryProvider);
        mockService.Verify(
            x => x.GetResponseAsync(
                It.Is<IEnumerable<ChatMessage>>(msgs => msgs.Count() == 2 && msgs.Any(m => m.Text == "Existing Chat History") && msgs.Any(m => m.Text == "test")),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()),
            Times.Once);
        mockOverrideChatHistoryProvider
            .Protected()
            .Verify<ValueTask<IEnumerable<ChatMessage>>>("InvokingCoreAsync", Times.Once(),
                ItExpr.Is<ChatHistoryProvider.InvokingContext>(x => x.RequestMessages.Count() == 1),
                ItExpr.IsAny<CancellationToken>());
        mockOverrideChatHistoryProvider
            .Protected()
            .Verify<ValueTask>("InvokedCoreAsync", Times.Once(),
                ItExpr.Is<ChatHistoryProvider.InvokedContext>(x => x.RequestMessages.Count() == 2 && x.ResponseMessages!.Count() == 1),
                ItExpr.IsAny<CancellationToken>());

        mockAgentOptionsChatHistoryProvider
            .Protected()
            .Verify<ValueTask<IEnumerable<ChatMessage>>>("InvokingCoreAsync", Times.Never(),
                ItExpr.IsAny<ChatHistoryProvider.InvokingContext>(),
                ItExpr.IsAny<CancellationToken>());
        mockAgentOptionsChatHistoryProvider
            .Protected()
            .Verify<ValueTask>("InvokedCoreAsync", Times.Never(),
                ItExpr.IsAny<ChatHistoryProvider.InvokedContext>(),
                ItExpr.IsAny<CancellationToken>());
    }

    #endregion

    #region End-to-End Chat History Persistence Tests

    /// <summary>
    /// Verifies that with per-service-call persistence (default), a simple request/response
    /// results in the correct chat history being persisted: [user, assistant].
    /// </summary>
    [Fact]
    public async Task RunAsync_PerServiceCallPersistence_SimpleResponse_PersistsCorrectHistoryAsync()
    {
        // Arrange & Act & Assert
        await ChatClientAgentTestHelper.RunAsync(
            inputMessages: [new(ChatRole.User, "Hello")],
            serviceCallExpectations:
            [
                new(new ChatResponse([new(ChatRole.Assistant, "Hi there")])),
            ],
            agentOptions: new()
            {
                ChatOptions = new() { Instructions = "Be helpful" },
                RequirePerServiceCallChatHistoryPersistence = true,
            },
            expectedServiceCallCount: 1,
            expectedHistory:
            [
                new(ChatRole.User, TextContains: "Hello"),
                new(ChatRole.Assistant, TextContains: "Hi there"),
            ]);
    }

    /// <summary>
    /// Verifies that with per-service-call persistence and a function calling loop,
    /// the full conversation is persisted: [user, assistant(FCC), tool(FRC), assistant(final)].
    /// </summary>
    [Fact]
    public async Task RunAsync_PerServiceCallPersistence_FunctionCallingLoop_PersistsCorrectHistoryAsync()
    {
        // Arrange
        var tool = AIFunctionFactory.Create(() => "Sunny, 22°C", "GetWeather", "Gets the weather");

        // Act & Assert
        await ChatClientAgentTestHelper.RunAsync(
            inputMessages: [new(ChatRole.User, "What's the weather?")],
            serviceCallExpectations:
            [
                // First call: model requests a function call
                new(new ChatResponse([new(ChatRole.Assistant,
                    [new FunctionCallContent("call1", "GetWeather", new Dictionary<string, object?> { ["city"] = "Amsterdam" })])])),
                // Second call: model returns final response after seeing function result
                new(new ChatResponse([new(ChatRole.Assistant, "The weather in Amsterdam is sunny and 22°C.")])),
            ],
            agentOptions: new()
            {
                ChatOptions = new() { Tools = [tool] },
                RequirePerServiceCallChatHistoryPersistence = true,
            },
            expectedServiceCallCount: 2,
            expectedHistory:
            [
                new(ChatRole.User, TextContains: "What's the weather?"),
                new(ChatRole.Assistant, ContentTypes: [typeof(FunctionCallContent)]),
                new(ChatRole.Tool, ContentTypes: [typeof(FunctionResultContent)]),
                new(ChatRole.Assistant, TextContains: "sunny and 22°C"),
            ]);
    }

    /// <summary>
    /// Verifies that with end-of-run persistence, a simple request/response
    /// results in the correct chat history being persisted: [user, assistant].
    /// </summary>
    [Fact]
    public async Task RunAsync_EndOfRunPersistence_SimpleResponse_PersistsCorrectHistoryAsync()
    {
        // Arrange & Act & Assert
        await ChatClientAgentTestHelper.RunAsync(
            inputMessages: [new(ChatRole.User, "Hello")],
            serviceCallExpectations:
            [
                new(new ChatResponse([new(ChatRole.Assistant, "Hi there")])),
            ],
            agentOptions: new()
            {
                ChatOptions = new() { Instructions = "Be helpful" },
            },
            expectedServiceCallCount: 1,
            expectedHistory:
            [
                new(ChatRole.User, TextContains: "Hello"),
                new(ChatRole.Assistant, TextContains: "Hi there"),
            ]);
    }

    /// <summary>
    /// Verifies that with end-of-run persistence and a function calling loop,
    /// the full conversation is persisted: [user, assistant(FCC), tool(FRC), assistant(final)].
    /// </summary>
    [Fact]
    public async Task RunAsync_EndOfRunPersistence_FunctionCallingLoop_PersistsCorrectHistoryAsync()
    {
        // Arrange
        var tool = AIFunctionFactory.Create(() => "Sunny, 22°C", "GetWeather", "Gets the weather");

        // Act & Assert
        await ChatClientAgentTestHelper.RunAsync(
            inputMessages: [new(ChatRole.User, "What's the weather?")],
            serviceCallExpectations:
            [
                new(new ChatResponse([new(ChatRole.Assistant,
                    [new FunctionCallContent("call1", "GetWeather", new Dictionary<string, object?> { ["city"] = "Amsterdam" })])])),
                new(new ChatResponse([new(ChatRole.Assistant, "The weather in Amsterdam is sunny and 22°C.")])),
            ],
            agentOptions: new()
            {
                ChatOptions = new() { Tools = [tool] },
            },
            expectedServiceCallCount: 2,
            expectedHistory:
            [
                new(ChatRole.User, TextContains: "What's the weather?"),
                new(ChatRole.Assistant, ContentTypes: [typeof(FunctionCallContent)]),
                new(ChatRole.Tool, ContentTypes: [typeof(FunctionResultContent)]),
                new(ChatRole.Assistant, TextContains: "sunny and 22°C"),
            ]);
    }

    /// <summary>
    /// Regression test for https://github.com/microsoft/agent-framework/issues/8441.
    /// When compaction runs inside the function-calling loop, the opening user message must still be persisted.
    /// </summary>
    [Fact]
    public async Task RunAsync_CompactionWithFunctionCallingLoop_PersistsOpeningUserMessageAsync()
    {
        // Arrange
        var tool = AIFunctionFactory.Create(() => "Sunny, 22°C", "GetWeather", "Gets the weather");
        ChatResponse toolCallResponse = new([new ChatMessage(ChatRole.Assistant,
            [new FunctionCallContent("call1", "GetWeather", new Dictionary<string, object?>())])]);
        ChatResponse finalResponse = new([new ChatMessage(ChatRole.Assistant, "The weather is sunny and 22°C.")]);
        Mock<IChatClient> mockService = new();
        List<List<ChatMessage>> serviceInputs = [];
        mockService
            .Setup(s => s.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Callback<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken>((messages, _, _) => serviceInputs.Add(messages.ToList()))
            .Returns<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken>((_, _, _) =>
                serviceInputs.Count == 1 ? Task.FromResult(toolCallResponse) : Task.FromResult(finalResponse));

        CompactionProvider compactionProvider = new(new TruncationCompactionStrategy(CompactionTriggers.TokensExceed(100000)));
        IChatClient chatClient = new ChatClientBuilder(mockService.Object)
            .UseAIContextProviders(compactionProvider)
            .Build();
        ChatClientAgent agent = new(chatClient, options: new()
        {
            ChatOptions = new() { Tools = [tool] },
        });

        // Act
        ChatClientAgentSession session = (await agent.CreateSessionAsync() as ChatClientAgentSession)!;
        await agent.RunAsync([new(ChatRole.User, "What's the weather?")], session);

        // Assert — the tool loop made two service calls and the complete conversation was persisted.
        Assert.Equal(2, serviceInputs.Count);
        Assert.Contains(serviceInputs[1], message => message.Contents.OfType<FunctionResultContent>().Any());

        InMemoryChatHistoryProvider historyProvider = Assert.IsType<InMemoryChatHistoryProvider>(agent.ChatHistoryProvider);
        List<ChatMessage> history = historyProvider.GetMessages(session);
        ChatClientAgentTestHelper.AssertMessagesMatch(
            history,
            [
                new(ChatRole.User, TextContains: "What's the weather?"),
                new(ChatRole.Assistant, ContentTypes: [typeof(FunctionCallContent)]),
                new(ChatRole.Tool, ContentTypes: [typeof(FunctionResultContent)]),
                new(ChatRole.Assistant, TextContains: "sunny and 22°C"),
            ]);
    }

    /// <summary>
    /// Regression test for https://github.com/microsoft/agent-framework/issues/8441.
    /// The streaming function-calling loop must also persist the opening user message when compaction is enabled.
    /// </summary>
    [Fact]
    public async Task RunStreamingAsync_CompactionWithFunctionCallingLoop_PersistsOpeningUserMessageAsync()
    {
        // Arrange
        var tool = AIFunctionFactory.Create(() => "Sunny, 22°C", "GetWeather", "Gets the weather");
        ChatResponseUpdate[] toolCallUpdates =
        [
            new ChatResponseUpdate(ChatRole.Assistant,
                [new FunctionCallContent("call1", "GetWeather", new Dictionary<string, object?>())])
        ];
        ChatResponseUpdate[] finalUpdates =
        [
            new ChatResponseUpdate(ChatRole.Assistant, "The weather is sunny and 22°C.")
        ];
        Mock<IChatClient> mockService = new();
        List<List<ChatMessage>> serviceInputs = [];
        mockService
            .Setup(s => s.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Callback<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken>((messages, _, _) => serviceInputs.Add(messages.ToList()))
            .Returns<IEnumerable<ChatMessage>, ChatOptions?, CancellationToken>((_, _, _) =>
                serviceInputs.Count == 1 ? toolCallUpdates.ToAsyncEnumerable() : finalUpdates.ToAsyncEnumerable());

        CompactionProvider compactionProvider = new(new TruncationCompactionStrategy(CompactionTriggers.TokensExceed(100000)));
        IChatClient chatClient = new ChatClientBuilder(mockService.Object)
            .UseAIContextProviders(compactionProvider)
            .Build();
        ChatClientAgent agent = new(chatClient, options: new()
        {
            ChatOptions = new() { Tools = [tool] },
        });

        // Act
        ChatClientAgentSession session = (await agent.CreateSessionAsync() as ChatClientAgentSession)!;
        await agent.RunStreamingAsync([new(ChatRole.User, "What's the weather?")], session).ToListAsync();

        // Assert — the streaming tool loop made two service calls and persisted the complete conversation.
        Assert.Equal(2, serviceInputs.Count);
        Assert.Contains(serviceInputs[1], message => message.Contents.OfType<FunctionResultContent>().Any());

        InMemoryChatHistoryProvider historyProvider = Assert.IsType<InMemoryChatHistoryProvider>(agent.ChatHistoryProvider);
        List<ChatMessage> history = historyProvider.GetMessages(session);
        ChatClientAgentTestHelper.AssertMessagesMatch(
            history,
            [
                new(ChatRole.User, TextContains: "What's the weather?"),
                new(ChatRole.Assistant, ContentTypes: [typeof(FunctionCallContent)]),
                new(ChatRole.Tool, ContentTypes: [typeof(FunctionResultContent)]),
                new(ChatRole.Assistant, TextContains: "sunny and 22°C"),
            ]);
    }

    /// <summary>
    /// Verifies that when the service returns a ConversationId (service-stored history),
    /// the session gets the ConversationId and no errors occur during the run.
    /// </summary>
    [Fact]
    public async Task RunAsync_ServiceStoredHistory_SetsConversationIdAndCompletesWithoutErrorAsync()
    {
        // Arrange & Act
        var result = await ChatClientAgentTestHelper.RunAsync(
            inputMessages: [new(ChatRole.User, "Hello")],
            serviceCallExpectations:
            [
                new(new ChatResponse([new(ChatRole.Assistant, "Hi there")]) { ConversationId = "thread-123" }),
            ],
            agentOptions: new()
            {
                ChatOptions = new() { Instructions = "Be helpful" },
            },
            expectedServiceCallCount: 1);

        // Assert — session should have the conversation id from the service
        Assert.Equal("thread-123", result.Session.ConversationId);
        Assert.Contains(result.Response.Messages, m => m.Text == "Hi there");
    }

    #endregion
}
