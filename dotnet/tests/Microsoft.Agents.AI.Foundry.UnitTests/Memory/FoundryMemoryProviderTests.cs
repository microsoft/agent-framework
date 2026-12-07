// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Moq;

namespace Microsoft.Agents.AI.Foundry.UnitTests.Memory;

/// <summary>
/// Tests for <see cref="FoundryMemoryProvider"/>.
/// </summary>
/// <remarks>
/// A mocked HTTP transport lets these tests exercise the public provider invocation without a live Foundry project.
/// These unit tests cover:
/// - Constructor parameter validation
/// - State initializer validation
/// - Memory search result handling
/// </remarks>
public sealed class FoundryMemoryProviderTests
{
    /// <summary>A provider without pending updates does not poll Foundry.</summary>
    [Fact]
    public async Task WhenUpdatesCompletedAsync_WithoutPendingUpdateDoesNotPollAsync()
    {
        // Arrange
        using TestableAIProjectClient testClient = new();
        FoundryMemoryProvider sut = new(testClient.Client, "store", _ => new(new FoundryMemoryProviderScope("notebook")));

        // Act
        await sut.WhenUpdatesCompletedAsync();

        // Assert
        Assert.Null(testClient.Handler.LastRequestUri);
    }

    /// <summary>Polling waits through transient statuses and stops after the update reaches a terminal success status.</summary>
    [Theory]
    [InlineData("completed")]
    [InlineData("superseded")]
    public async Task WhenUpdatesCompletedAsync_PollsUntilSuccessfulThenClearsPendingUpdateAsync(string terminalStatus)
    {
        // Arrange
        using TestableAIProjectClient testClient = new();
        FoundryMemoryProvider sut = new(testClient.Client, "store", _ => new(new FoundryMemoryProviderScope("notebook")));
        await sut.InvokedAsync(CreateMemoryUpdateContext());
        testClient.Handler.UpdateResultResponses.Enqueue("""{"update_id":"test-update-id","status":"queued"}""");
        testClient.Handler.UpdateResultResponses.Enqueue("""{"update_id":"test-update-id","status":"in_progress"}""");
        testClient.Handler.UpdateResultResponses.Enqueue($$"""{"update_id":"test-update-id","status":"{{terminalStatus}}"}""");

        // Act
        await sut.WhenUpdatesCompletedAsync(TimeSpan.Zero);
        await sut.WhenUpdatesCompletedAsync(TimeSpan.Zero);

        // Assert
        Assert.Empty(testClient.Handler.UpdateResultResponses);
        Assert.NotNull(testClient.Handler.LastRequestUri);
        Assert.Equal("/api/projects/test-project/memory_stores/store/updates/test-update-id", new Uri(testClient.Handler.LastRequestUri).AbsolutePath);
    }

    /// <summary>A polling failure identifies the pending update and leaves it available for a later poll.</summary>
    [Fact]
    public async Task WhenUpdatesCompletedAsync_ReportsFailureAndKeepsPendingUpdateAsync()
    {
        // Arrange
        using TestableAIProjectClient testClient = new();
        FoundryMemoryProvider sut = new(testClient.Client, "store", _ => new(new FoundryMemoryProviderScope("notebook")));
        await sut.InvokedAsync(CreateMemoryUpdateContext());
        testClient.Handler.UpdateResultResponses.Enqueue("""{"update_id":"test-update-id","status":"failed"}""");
        testClient.Handler.UpdateResultResponses.Enqueue("""{"update_id":"test-update-id","status":"completed"}""");

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(() => sut.WhenUpdatesCompletedAsync(TimeSpan.Zero));
        await sut.WhenUpdatesCompletedAsync(TimeSpan.Zero);

        // Assert
        Assert.Contains("Memory update operation 'test-update-id' failed", exception.Message, StringComparison.Ordinal);
        Assert.Empty(testClient.Handler.UpdateResultResponses);
    }

    /// <summary>A canceled wait does not poll Foundry or discard the pending update.</summary>
    [Fact]
    public async Task WhenUpdatesCompletedAsync_HonorsCancellationBeforePollingAsync()
    {
        // Arrange
        using TestableAIProjectClient testClient = new();
        FoundryMemoryProvider sut = new(testClient.Client, "store", _ => new(new FoundryMemoryProviderScope("notebook")));
        await sut.InvokedAsync(CreateMemoryUpdateContext());
        testClient.Handler.UpdateResultResponses.Enqueue("""{"update_id":"test-update-id","status":"completed"}""");
        CancellationToken cancellationToken = new(canceled: true);

        // Act
        var exception = await Assert.ThrowsAsync<OperationCanceledException>(
            () => sut.WhenUpdatesCompletedAsync(TimeSpan.Zero, cancellationToken));

        // Assert
        Assert.Equal(cancellationToken, exception.CancellationToken);
        Assert.Equal(System.Net.Http.HttpMethod.Post, testClient.Handler.LastRequestMethod);
        Assert.Single(testClient.Handler.UpdateResultResponses);
        await sut.WhenUpdatesCompletedAsync(TimeSpan.Zero);
        Assert.Empty(testClient.Handler.UpdateResultResponses);
    }

    private static AIContextProvider.InvokedContext CreateMemoryUpdateContext()
    {
        var invocation = CreateInvokingContext();
        return new(invocation.Agent, invocation.Session,
            [new ChatMessage(ChatRole.User, "Find a notebook")],
            [new ChatMessage(ChatRole.Assistant, "Found a notebook")]);
    }

    /// <summary>Memory updates keep the text conversation in order and omit blank or tool messages.</summary>
    [Fact]
    public async Task InvokedAsync_SendsOnlySupportedNonBlankMessagesAsync()
    {
        // Arrange
        using TestableAIProjectClient testClient = new();
        FoundryMemoryProvider sut = new(testClient.Client, "store", _ => new(new FoundryMemoryProviderScope("notebook")));
        var invocation = CreateInvokingContext();
        var context = new AIContextProvider.InvokedContext(
            invocation.Agent,
            invocation.Session,
            [new ChatMessage(ChatRole.System, "Catalog instructions"), new ChatMessage(ChatRole.User, "Find a notebook"), new ChatMessage(ChatRole.User, " ")],
            [new ChatMessage(ChatRole.Tool, "Inventory payload"), new ChatMessage(ChatRole.Assistant, "Found a blue notebook")]);

        // Act
        await sut.InvokedAsync(context);

        // Assert
        Assert.NotNull(testClient.Handler.LastRequestUri);
        Assert.EndsWith(":update_memories", new Uri(testClient.Handler.LastRequestUri).AbsolutePath, StringComparison.Ordinal);
        Assert.NotNull(testClient.Handler.LastRequestBody);
        using var request = JsonDocument.Parse(testClient.Handler.LastRequestBody);
        Assert.Equal("notebook", request.RootElement.GetProperty("scope").GetString());
        Assert.Collection(request.RootElement.GetProperty("items").EnumerateArray(),
            item => AssertMessage(item, "system", "Catalog instructions"),
            item => AssertMessage(item, "user", "Find a notebook"),
            item => AssertMessage(item, "assistant", "Found a blue notebook"));

        static void AssertMessage(JsonElement item, string role, string text)
        {
            Assert.Equal(role, item.GetProperty("role").GetString());
            Assert.Contains(text, item.GetProperty("content").GetRawText(), StringComparison.Ordinal);
        }
    }

    /// <summary>An invocation without conversational text does not produce a memory update.</summary>
    [Fact]
    public async Task InvokedAsync_SkipsUpdateWhenNoMessagesCanBeStoredAsync()
    {
        // Arrange
        using TestableAIProjectClient testClient = new();
        FoundryMemoryProvider sut = new(testClient.Client, "store", _ => new(new FoundryMemoryProviderScope("notebook")));
        var invocation = CreateInvokingContext();
        var context = new AIContextProvider.InvokedContext(
            invocation.Agent,
            invocation.Session,
            [new ChatMessage(ChatRole.User, " ")],
            [new ChatMessage(ChatRole.Tool, "Inventory payload")]);

        // Act
        await sut.InvokedAsync(context);

        // Assert
        Assert.Null(testClient.Handler.LastRequestUri);
    }

    /// <summary>A turn without searchable text does not issue a memory search or add context.</summary>
    [Theory]
    [InlineData(null)]
    [InlineData("  \t")]
    public async Task InvokingAsync_WithoutSearchableTextSkipsSearchAsync(string? input)
    {
        // Arrange
        using TestableAIProjectClient testClient = new();
        FoundryMemoryProvider sut = new(testClient.Client, "store", _ => new(new FoundryMemoryProviderScope("notebook")));
        var invocation = new AIContextProvider.InvokingContext(
            new Mock<AIAgent>().Object,
            new Mock<AgentSession>().Object,
            new AIContext { Messages = input is null ? null : [new ChatMessage(ChatRole.User, input)] });

        // Act
        AIContext result = await sut.InvokingAsync(invocation);

        // Assert
        Assert.Null(testClient.Handler.LastRequestUri);
        if (input is null)
        {
            Assert.Empty(result.Messages ?? []);
        }
        else
        {
            Assert.NotNull(result.Messages);
            Assert.Equal(input, Assert.Single(result.Messages).Text);
        }
    }

    /// <summary>A missing session state fails before issuing a search request.</summary>
    [Fact]
    public async Task InvokingAsync_RejectsNullStateFromInitializerAsync()
    {
        // Arrange
        using TestableAIProjectClient testClient = new();
        FoundryMemoryProvider sut = new(testClient.Client, "store", _ => null!);

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(
            () => sut.InvokingAsync(CreateInvokingContext()).AsTask());

        // Assert
        Assert.Contains("State initializer must return a non-null state", exception.Message, StringComparison.Ordinal);
        Assert.Null(testClient.Handler.LastRequestUri);
    }

    [Theory]
    [InlineData("""{"memories":[]}""")]
    [InlineData("""{"memories":[{"memory_item":{"content":""}},{"memory_item":{"content":"   "}}]}""")]
    public async Task InvokingAsync_WhenSearchReturnsNoUsableMemories_ReturnsOnlyInputMessagesAsync(string searchResponse)
    {
        // Arrange
        using TestableAIProjectClient testClient = new(searchMemoriesResponse: searchResponse);
        Mock<ILoggerFactory> loggerFactory = CreateErrorFailingLoggerFactory();
        FoundryMemoryProvider sut = new(
            testClient.Client,
            "store",
            stateInitializer: _ => new(new FoundryMemoryProviderScope("test")),
            loggerFactory: loggerFactory.Object);
        AIContextProvider.InvokingContext invocation = CreateInvokingContext();

        // Act
        AIContext result = await sut.InvokingAsync(invocation);

        // Assert
        Assert.Contains(
            "/memory_stores/store:search_memories",
            testClient.Handler.LastRequestUri!,
            StringComparison.Ordinal);
        ChatMessage message = Assert.Single(result.Messages!);
        Assert.Equal(ChatRole.User, message.Role);
        Assert.Equal("What do I prefer?", message.Text);
    }

    [Fact]
    public async Task InvokingAsync_WhenSearchReturnsMemories_InjectsMemoryMessageAsync()
    {
        // Arrange
        using TestableAIProjectClient testClient = new(
            searchMemoriesResponse:
                """
                {
                  "search_id": "search-1",
                  "memories": [
                    {
                      "memory_item": {
                        "memory_id": "memory-1",
                        "updated_at": 0,
                        "scope": "test",
                        "content": "The user prefers concise answers.",
                        "kind": "user_profile"
                      }
                    }
                  ]
                }
                """);
        FoundryMemoryProvider sut = new(
            testClient.Client,
            "store",
            stateInitializer: _ => new(new FoundryMemoryProviderScope("test")));
        AIContextProvider.InvokingContext invocation = CreateInvokingContext();

        // Act
        AIContext result = await sut.InvokingAsync(invocation);

        // Assert
        ChatMessage[] messages = result.Messages!.ToArray();
        Assert.Equal(2, messages.Length);
        Assert.Equal("What do I prefer?", messages[0].Text);
        Assert.Equal(ChatRole.User, messages[1].Role);
        Assert.Equal(
            "## Memories\nConsider the following memories when answering user questions:\nThe user prefers concise answers.",
            messages[1].Text);
    }

    /// <summary>Foundry memory telemetry honors configured redaction without changing the model context.</summary>
    [Theory]
    [InlineData(false, false, "<redacted>")]
    [InlineData(false, true, "***")]
    [InlineData(true, true, "notebook")]
    public async Task InvokingAsync_RedactsScopeAndMemoryTextInSearchLogsAsync(bool enableSensitiveTelemetry, bool useCustomRedactor, string expectedScope)
    {
        // Arrange
        const string MemoryText = "Prefers concise answers.";
        const string ContextPrompt = "Retrieved preferences:";
        using TestableAIProjectClient testClient = new(
            searchMemoriesResponse: """{"memories":[{"memory_item":{"content":"Prefers concise answers."}}]}""");
        Mock<ILogger> logger = new();
        logger.Setup(value => value.IsEnabled(LogLevel.Information)).Returns(true);
        logger.Setup(value => value.IsEnabled(LogLevel.Trace)).Returns(true);
        Mock<ILoggerFactory> loggerFactory = new();
        loggerFactory.Setup(factory => factory.CreateLogger(It.IsAny<string>())).Returns(logger.Object);
        FoundryMemoryProvider sut = new(
            testClient.Client,
            "store",
            _ => new(new FoundryMemoryProviderScope("notebook")),
            new FoundryMemoryProviderOptions
            {
                ContextPrompt = ContextPrompt,
                EnableSensitiveTelemetryData = enableSensitiveTelemetry,
                Redactor = useCustomRedactor ? new ReplacingRedactor("***") : null,
            },
            loggerFactory.Object);

        // Act
        AIContext result = await sut.InvokingAsync(CreateInvokingContext());

        // Assert
        string expectedContext = $"{ContextPrompt}\n{MemoryText}";
        Assert.NotNull(result.Messages);
        Assert.Equal(expectedContext, result.Messages.Last().Text);
        var logStates = logger.Invocations
            .Where(invocation => invocation.Method.Name == nameof(ILogger.Log))
            .ToDictionary(
                invocation => Assert.IsType<LogLevel>(invocation.Arguments[0]),
                invocation => Assert.IsAssignableFrom<IReadOnlyList<KeyValuePair<string, object?>>>(invocation.Arguments[2])
                    .ToDictionary(property => property.Key, property => property.Value));
        Assert.Equal(expectedScope, logStates[LogLevel.Information]["Scope"]);
        Assert.Equal(expectedScope, logStates[LogLevel.Trace]["Scope"]);
        Assert.Equal(enableSensitiveTelemetry ? expectedContext : expectedScope, logStates[LogLevel.Trace]["MessageText"]);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task InvokingAsync_WhenRequestIsCanceled_PropagatesOnlyCallerCancellationAsync(bool cancelCaller)
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        using TestableAIProjectClient testClient = new();
        testClient.Handler.OnSend = cancellationToken =>
        {
            if (cancelCaller)
            {
                cts.Cancel();
                cancellationToken.ThrowIfCancellationRequested();
            }

            throw new TaskCanceledException("Request timed out.");
        };
        Mock<ILogger> logger = new();
        logger.Setup(value => value.IsEnabled(LogLevel.Error)).Returns(true);
        Mock<ILoggerFactory> loggerFactory = new();
        loggerFactory.Setup(factory => factory.CreateLogger(It.IsAny<string>())).Returns(logger.Object);
        FoundryMemoryProvider sut = new(testClient.Client, "store", _ => new(new FoundryMemoryProviderScope("test")), loggerFactory: loggerFactory.Object);
        var context = CreateInvokingContext();

        // Act & Assert
        if (cancelCaller)
        {
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => sut.InvokingAsync(context, cts.Token).AsTask());
        }
        else
        {
            var result = await sut.InvokingAsync(context, cts.Token);
            Assert.Same(Assert.Single(context.AIContext.Messages!), Assert.Single(result.Messages!));
        }

        Assert.Contains(":search_memories", testClient.Handler.LastRequestUri!);
        logger.Verify(
            value => value.Log(LogLevel.Error, It.IsAny<EventId>(), It.IsAny<It.IsAnyType>(), It.IsAny<Exception?>(), It.IsAny<Func<It.IsAnyType, Exception?, string>>()),
            cancelCaller ? Times.Never() : Times.Once());
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task InvokedAsync_WhenRequestIsCanceled_PropagatesOnlyCallerCancellationAsync(bool cancelCaller)
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        using TestableAIProjectClient testClient = new();
        testClient.Handler.OnSend = cancellationToken =>
        {
            if (cancelCaller)
            {
                cts.Cancel();
                cancellationToken.ThrowIfCancellationRequested();
            }

            throw new TaskCanceledException("Request timed out.");
        };
        Mock<ILogger> logger = new();
        logger.Setup(value => value.IsEnabled(LogLevel.Error)).Returns(true);
        Mock<ILoggerFactory> loggerFactory = new();
        loggerFactory.Setup(factory => factory.CreateLogger(It.IsAny<string>())).Returns(logger.Object);
        FoundryMemoryProvider sut = new(testClient.Client, "store", _ => new(new FoundryMemoryProviderScope("test")), loggerFactory: loggerFactory.Object);
        var invokingContext = CreateInvokingContext();
        var context = new AIContextProvider.InvokedContext(invokingContext.Agent, invokingContext.Session, invokingContext.AIContext.Messages!, []);

        // Act & Assert
        if (cancelCaller)
        {
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => sut.InvokedAsync(context, cts.Token).AsTask());
        }
        else
        {
            await sut.InvokedAsync(context, cts.Token);
        }

        Assert.Contains(":update_memories", testClient.Handler.LastRequestUri!);
        logger.Verify(
            value => value.Log(LogLevel.Error, It.IsAny<EventId>(), It.IsAny<It.IsAnyType>(), It.IsAny<Exception?>(), It.IsAny<Func<It.IsAnyType, Exception?, string>>()),
            cancelCaller ? Times.Never() : Times.Once());
    }

    [Fact]
    public void Constructor_Throws_WhenClientIsNull()
    {
        // Act & Assert
        ArgumentNullException ex = Assert.Throws<ArgumentNullException>(() => new FoundryMemoryProvider(
            null!,
            "store",
            stateInitializer: _ => new(new FoundryMemoryProviderScope("test"))));
        Assert.Equal("client", ex.ParamName);
    }

    [Fact]
    public void Constructor_Throws_WhenStateInitializerIsNull()
    {
        // Arrange
        using TestableAIProjectClient testClient = new();

        // Act & Assert
        ArgumentNullException ex = Assert.Throws<ArgumentNullException>(() => new FoundryMemoryProvider(
            testClient.Client,
            "store",
            stateInitializer: null!));
        Assert.Equal("stateInitializer", ex.ParamName);
    }

    [Fact]
    public void Constructor_Throws_WhenMemoryStoreNameIsEmpty()
    {
        // Arrange
        using TestableAIProjectClient testClient = new();

        // Act & Assert
        ArgumentException ex = Assert.Throws<ArgumentException>(() => new FoundryMemoryProvider(
            testClient.Client,
            "",
            stateInitializer: _ => new(new FoundryMemoryProviderScope("test"))));
        Assert.Equal("memoryStoreName", ex.ParamName);
    }

    [Fact]
    public void Constructor_Throws_WhenMemoryStoreNameIsNull()
    {
        // Arrange
        using TestableAIProjectClient testClient = new();

        // Act & Assert
        ArgumentNullException ex = Assert.Throws<ArgumentNullException>(() => new FoundryMemoryProvider(
            testClient.Client,
            null!,
            stateInitializer: _ => new(new FoundryMemoryProviderScope("test"))));
        Assert.Equal("memoryStoreName", ex.ParamName);
    }

    [Fact]
    public void Scope_Throws_WhenScopeIsNull()
    {
        // Act & Assert
        Assert.Throws<ArgumentNullException>(() => new FoundryMemoryProviderScope(null!));
    }

    [Fact]
    public void Scope_Throws_WhenScopeIsEmpty()
    {
        // Act & Assert
        Assert.Throws<ArgumentException>(() => new FoundryMemoryProviderScope(""));
    }

    [Fact]
    public void StateInitializer_Throws_WhenScopeIsNull()
    {
        // Arrange
        using TestableAIProjectClient testClient = new();
        FoundryMemoryProvider sut = new(
            testClient.Client,
            "store",
            stateInitializer: _ => new(null!));

        // Act & Assert - state initializer validation is deferred to first use
        Assert.Throws<ArgumentNullException>(() =>
        {
            // Force state initialization by creating a session-like scenario
            // The validation happens inside the ValidateStateInitializer wrapper
            try
            {
                // The stateInitializer wraps with validation, so calling it will throw
                var field = typeof(FoundryMemoryProvider).GetField("_sessionState", System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Instance);
                var sessionState = field!.GetValue(sut);
                var method = sessionState!.GetType().GetMethod("GetOrInitializeState");
                method!.Invoke(sessionState, [null]);
            }
            catch (System.Reflection.TargetInvocationException tie) when (tie.InnerException is not null)
            {
                throw tie.InnerException;
            }
        });
    }

    [Fact]
    public void Constructor_Succeeds_WithValidParameters()
    {
        // Arrange
        using TestableAIProjectClient testClient = new();

        // Act
        FoundryMemoryProvider sut = new(
            testClient.Client,
            "my-store",
            stateInitializer: _ => new(new FoundryMemoryProviderScope("user-456")));

        // Assert
        Assert.NotNull(sut);
    }

    private static AIContextProvider.InvokingContext CreateInvokingContext() => new(
        new Mock<AIAgent>().Object,
        new Mock<AgentSession>().Object,
        new AIContext { Messages = [new ChatMessage(ChatRole.User, "What do I prefer?")] });

    private static Mock<ILoggerFactory> CreateErrorFailingLoggerFactory()
    {
        Mock<ILogger> mockLogger = new(MockBehavior.Strict);
        mockLogger.Setup(logger => logger.IsEnabled(LogLevel.Information)).Returns(false);
        mockLogger.Setup(logger => logger.IsEnabled(LogLevel.Error)).Returns(true);

        Mock<ILoggerFactory> loggerFactory = new(MockBehavior.Strict);
        loggerFactory.Setup(factory => factory.CreateLogger(It.IsAny<string>())).Returns(mockLogger.Object);

        return loggerFactory;
    }
}
