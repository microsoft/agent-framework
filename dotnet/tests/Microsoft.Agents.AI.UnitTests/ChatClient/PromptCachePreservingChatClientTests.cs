// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Generic;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.UnitTests;

/// <summary>
/// Unit tests for <see cref="PromptCachePreservingChatClient"/> and its default pipeline registration.
/// </summary>
public sealed class PromptCachePreservingChatClientTests
{
    [Fact]
    public async Task GetResponseAsync_OutsideAgentRun_PassesThroughUnchangedAsync()
    {
        // Arrange
        var innerClient = CreateMockChatClient(
            new ChatResponse([new ChatMessage(ChatRole.Assistant, "Hello")]),
            []);
        using var decorator = new PromptCachePreservingChatClient(innerClient);

        // Act
        ChatResponse response = await decorator.GetResponseAsync([new ChatMessage(ChatRole.User, "Hi")]);

        // Assert
        ChatMessage message = Assert.Single(response.Messages);
        Assert.Null(message.AuthorName);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_OutsideAgentRun_PassesThroughUnchangedAsync()
    {
        // Arrange
        var innerClient = CreateMockChatClient(
            new ChatResponse([]),
            [new ChatResponseUpdate(ChatRole.Assistant, "Hello")]);
        using var decorator = new PromptCachePreservingChatClient(innerClient);

        // Act
        List<ChatResponseUpdate> updates = [];
        await foreach (var update in decorator.GetStreamingResponseAsync([new ChatMessage(ChatRole.User, "Hi")]))
        {
            updates.Add(update);
        }

        // Assert
        ChatResponseUpdate single = Assert.Single(updates);
        Assert.Null(single.AuthorName);
    }

    [Fact]
    public async Task GetResponseAsync_UnnamedAgent_LeavesAuthorNameNullAsync()
    {
        // Arrange
        var innerClient = CreateMockChatClient(
            new ChatResponse([new ChatMessage(ChatRole.Assistant, "Hello")]),
            []);
        using var decorator = new PromptCachePreservingChatClient(innerClient);
        var agent = new TestAgent(name: null, decorator);

        // Act
        AgentResponse response = await agent.RunAsync([new ChatMessage(ChatRole.User, "Hi")]);

        // Assert
        ChatMessage message = Assert.Single(response.Messages);
        Assert.Null(message.AuthorName);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_UnnamedAgent_LeavesAuthorNameNullAsync()
    {
        // Arrange
        var innerClient = CreateMockChatClient(
            new ChatResponse([]),
            [new ChatResponseUpdate(ChatRole.Assistant, "Hello")]);
        using var decorator = new PromptCachePreservingChatClient(innerClient);
        var agent = new TestAgent(name: null, decorator);

        // Act
        List<AgentResponseUpdate> updates = [];
        await foreach (var update in agent.RunStreamingAsync([new ChatMessage(ChatRole.User, "Hi")]))
        {
            updates.Add(update);
        }

        // Assert
        AgentResponseUpdate single = Assert.Single(updates);
        Assert.Null(single.AuthorName);
    }

    [Fact]
    public async Task GetResponseAsync_NamedAgent_SetsAuthorNameAndPreservesExistingAsync()
    {
        // Arrange
        var innerClient = CreateMockChatClient(
            new ChatResponse([
                new ChatMessage(ChatRole.Assistant, "Unattributed"),
                new ChatMessage(ChatRole.Assistant, "Attributed") { AuthorName = "ExistingAuthor" },
            ]),
            []);
        using var decorator = new PromptCachePreservingChatClient(innerClient);
        var agent = new TestAgent(name: "TestAgent", decorator);

        // Act
        AgentResponse response = await agent.RunAsync([new ChatMessage(ChatRole.User, "Hi")]);

        // Assert
        Assert.Equal(2, response.Messages.Count);
        Assert.Equal("TestAgent", response.Messages[0].AuthorName);
        Assert.Equal("ExistingAuthor", response.Messages[1].AuthorName);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_NamedAgent_SetsAuthorNamePreservesExistingAndHandlesNullUpdateAsync()
    {
        // Arrange
        var innerClient = CreateMockChatClient(
            new ChatResponse([]),
            [
                new ChatResponseUpdate(ChatRole.Assistant, "Part 1"),
                null!,
                new ChatResponseUpdate(ChatRole.Assistant, "Part 2") { AuthorName = "ExistingAuthor" },
            ]);
        using var decorator = new PromptCachePreservingChatClient(innerClient);
        var agent = new TestAgent(name: "TestAgent", decorator);

        // Act
        List<ChatResponseUpdate?> received = [];
        await foreach (var update in agent.RunStreamingRawAsync([new ChatMessage(ChatRole.User, "Hi")]))
        {
            received.Add(update);
        }

        // Assert
        Assert.Equal(3, received.Count);
        Assert.Equal("TestAgent", received[0]?.AuthorName);
        Assert.Null(received[1]);
        Assert.Equal("ExistingAuthor", received[2]?.AuthorName);
    }

    [Fact]
    public void WithDefaultAgentMiddleware_NamedAgent_InjectsDecoratorBelowPersistenceAndAboveDeferredOtel()
    {
        // Arrange
        var innerClient = new Mock<IChatClient>().Object;
        var options = new ChatClientAgentOptions
        {
            Name = "TestAgent",
            RequirePerServiceCallChatHistoryPersistence = true,
        };

        // Act
        var pipeline = innerClient.WithDefaultAgentMiddleware(options);

        // Assert
        var ficc = pipeline.GetService<FunctionInvokingChatClient>();
        Assert.NotNull(ficc);

        var persistence = ficc.GetService<PerServiceCallChatHistoryPersistingChatClient>();
        Assert.NotNull(persistence);

        var promptCache = persistence.GetService<PromptCachePreservingChatClient>();
        Assert.NotNull(promptCache);

        Assert.Null(promptCache.GetService<FunctionInvokingChatClient>());
        Assert.Null(promptCache.GetService<PerServiceCallChatHistoryPersistingChatClient>());
        Assert.NotNull(promptCache.GetService<DeferredOpenTelemetryChatClient>());
    }

    [Fact]
    public void WithDefaultAgentMiddleware_UnnamedAgent_DoesNotInjectDecorator()
    {
        // Arrange
        var innerClient = new Mock<IChatClient>().Object;
        var options = new ChatClientAgentOptions { Name = null };

        // Act
        var pipeline = innerClient.WithDefaultAgentMiddleware(options);

        // Assert
        Assert.Null(pipeline.GetService<PromptCachePreservingChatClient>());
    }

    [Fact]
    public void WithDefaultAgentMiddleware_WhenAlreadyPresent_DoesNotDuplicateDecorator()
    {
        // Arrange
        var leafClient = new Mock<IChatClient>().Object;
        using var existing = new PromptCachePreservingChatClient(leafClient);
        var options = new ChatClientAgentOptions { Name = "TestAgent" };

        // Act
        var pipeline = existing.WithDefaultAgentMiddleware(options);

        // Assert
        Assert.Same(existing, pipeline.GetService<PromptCachePreservingChatClient>());
    }

    private static IChatClient CreateMockChatClient(ChatResponse response, IReadOnlyList<ChatResponseUpdate?> streamUpdates)
    {
        var mock = new Mock<IChatClient>();
        mock.Setup(c => c.GetResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .ReturnsAsync(response);
        mock.Setup(c => c.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions>(),
                It.IsAny<CancellationToken>()))
            .Returns(() => StreamAsync(streamUpdates));
        return mock.Object;

        static async IAsyncEnumerable<ChatResponseUpdate> StreamAsync(IReadOnlyList<ChatResponseUpdate?> items)
        {
            await Task.Yield();
            foreach (var item in items)
            {
                yield return item!;
            }
        }
    }

    private sealed class TestAgent(string? name, IChatClient chatClient) : AIAgent
    {
        public override string? Name => name;

        public async IAsyncEnumerable<ChatResponseUpdate?> RunStreamingRawAsync(
            IEnumerable<ChatMessage> messages,
            [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            CurrentRunContext = new(this, null, [.. messages], null);
            await foreach (var update in chatClient.GetStreamingResponseAsync(messages, cancellationToken: cancellationToken))
            {
                yield return update;
            }
        }

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default)
            => new(new ChatClientAgentSession());

        protected override ValueTask<JsonElement> SerializeSessionCoreAsync(AgentSession session, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
            => default;

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(JsonElement serializedState, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
            => new(new ChatClientAgentSession());

        protected override async Task<AgentResponse> RunCoreAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            CancellationToken cancellationToken = default)
        {
            ChatResponse response = await chatClient.GetResponseAsync(messages, cancellationToken: cancellationToken);
            return new AgentResponse(response);
        }

        protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
            IEnumerable<ChatMessage> messages,
            AgentSession? session = null,
            AgentRunOptions? options = null,
            [EnumeratorCancellation] CancellationToken cancellationToken = default)
        {
            await foreach (var update in chatClient.GetStreamingResponseAsync(messages, cancellationToken: cancellationToken))
            {
                yield return new AgentResponseUpdate(update);
            }
        }
    }
}
