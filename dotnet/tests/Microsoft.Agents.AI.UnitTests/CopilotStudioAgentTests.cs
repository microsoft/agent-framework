// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.CopilotStudio;
using Microsoft.Agents.CopilotStudio.Client;
using Microsoft.Agents.Core.Models;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;
using Moq;
using Moq.Protected;

namespace Microsoft.Agents.AI.UnitTests;

/// <summary>
/// Unit tests for the <see cref="CopilotStudioAgent"/> class.
/// </summary>
public class CopilotStudioAgentTests
{
    private static CopilotClient CreateTestCopilotClient()
    {
        // Create mock dependencies for CopilotClient
        var mockSettings = new Mock<ConnectionSettings>();
        var mockHttpClientFactory = new Mock<IHttpClientFactory>();
        var mockHttpClient = new Mock<HttpClient>();
        mockHttpClientFactory.Setup(f => f.CreateClient(It.IsAny<string>())).Returns(mockHttpClient.Object);

        return new CopilotClient(mockSettings.Object, mockHttpClientFactory.Object, NullLogger.Instance, "test-client");
    }

    #region GetService Method Tests

    /// <summary>
    /// Verify that GetService returns CopilotClient when requested.
    /// </summary>
    [Fact]
    public void GetService_RequestingCopilotClient_ReturnsCopilotClient()
    {
        // Arrange
        var client = CreateTestCopilotClient();
        var agent = new CopilotStudioAgent(client, NullLoggerFactory.Instance);

        // Act
        var result = agent.GetService(typeof(CopilotClient));

        // Assert
        Assert.NotNull(result);
        Assert.Same(client, result);
    }

    /// <summary>
    /// Verify that GetService returns AIAgentMetadata when requested.
    /// </summary>
    [Fact]
    public void GetService_RequestingAIAgentMetadata_ReturnsMetadata()
    {
        // Arrange
        var client = CreateTestCopilotClient();
        var agent = new CopilotStudioAgent(client, NullLoggerFactory.Instance);

        // Act
        var result = agent.GetService(typeof(AIAgentMetadata));

        // Assert
        Assert.NotNull(result);
        Assert.IsType<AIAgentMetadata>(result);
        var metadata = (AIAgentMetadata)result;
        Assert.Equal("copilot-studio", metadata.ProviderName);
    }

    /// <summary>
    /// Verify that GetService returns null for unknown service types.
    /// </summary>
    [Fact]
    public void GetService_RequestingUnknownServiceType_ReturnsNull()
    {
        // Arrange
        var client = CreateTestCopilotClient();
        var agent = new CopilotStudioAgent(client, NullLoggerFactory.Instance);

        // Act
        var result = agent.GetService(typeof(string));

        // Assert
        Assert.Null(result);
    }

    /// <summary>
    /// Verify that GetService with serviceKey parameter returns null for unknown service types.
    /// </summary>
    [Fact]
    public void GetService_WithServiceKey_ReturnsNull()
    {
        // Arrange
        var client = CreateTestCopilotClient();
        var agent = new CopilotStudioAgent(client, NullLoggerFactory.Instance);

        // Act
        var result = agent.GetService(typeof(string), "test-key");

        // Assert
        Assert.Null(result);
    }

    /// <summary>
    /// Verify that GetService calls base.GetService() first and returns the agent itself when requesting CopilotStudioAgent type.
    /// </summary>
    [Fact]
    public void GetService_RequestingCopilotStudioAgentType_ReturnsBaseImplementation()
    {
        // Arrange
        var client = CreateTestCopilotClient();
        var agent = new CopilotStudioAgent(client, NullLoggerFactory.Instance);

        // Act
        var result = agent.GetService(typeof(CopilotStudioAgent));

        // Assert
        Assert.NotNull(result);
        Assert.Same(agent, result);
    }

    /// <summary>
    /// Verify that GetService calls base.GetService() first and returns the agent itself when requesting AIAgent type.
    /// </summary>
    [Fact]
    public void GetService_RequestingAIAgentType_ReturnsBaseImplementation()
    {
        // Arrange
        var client = CreateTestCopilotClient();
        var agent = new CopilotStudioAgent(client, NullLoggerFactory.Instance);

        // Act
        var result = agent.GetService(typeof(AIAgent));

        // Assert
        Assert.NotNull(result);
        Assert.Same(agent, result);
    }

    /// <summary>
    /// Verify that GetService calls base.GetService() first but continues to derived logic when base returns null.
    /// </summary>
    [Fact]
    public void GetService_RequestingCopilotClientWithServiceKey_CallsBaseFirstThenDerivedLogic()
    {
        // Arrange
        var client = CreateTestCopilotClient();
        var agent = new CopilotStudioAgent(client, NullLoggerFactory.Instance);

        // Act - Request CopilotClient with a service key (base.GetService will return null due to serviceKey)
        var result = agent.GetService(typeof(CopilotClient), "some-key");

        // Assert
        Assert.NotNull(result);
        Assert.Same(client, result);
    }

    /// <summary>
    /// Verify that GetService returns consistent AIAgentMetadata across multiple calls.
    /// </summary>
    [Fact]
    public void GetService_RequestingAIAgentMetadata_ReturnsConsistentMetadata()
    {
        // Arrange
        var client = CreateTestCopilotClient();
        var agent = new CopilotStudioAgent(client, NullLoggerFactory.Instance);

        // Act
        var result1 = agent.GetService(typeof(AIAgentMetadata));
        var result2 = agent.GetService(typeof(AIAgentMetadata));

        // Assert
        Assert.NotNull(result1);
        Assert.NotNull(result2);
        Assert.Same(result1, result2); // Should return the same instance
        Assert.IsType<AIAgentMetadata>(result1);
        var metadata = (AIAgentMetadata)result1;
        Assert.Equal("copilot-studio", metadata.ProviderName);
    }

    #endregion

    /// <summary>
    /// A persisted session retains its service conversation ID and arbitrary state.
    /// </summary>
    [Fact]
    public async Task SerializeAndDeserializeSession_RestoresConversationAndStateAsync()
    {
        // Arrange
        var agent = new CopilotStudioAgent(CreateTestCopilotClient());
        var session = await agent.CreateSessionAsync("conversation-42");
        session.StateBag.SetValue("bookmark", "chapter <3>");

        // Act
        var serialized = await agent.SerializeSessionAsync(session);
        var restored = Assert.IsType<CopilotStudioAgentSession>(await agent.DeserializeSessionAsync(serialized));

        // Assert
        Assert.Equal("conversation-42", serialized.GetProperty("serviceSessionId").GetString());
        Assert.Equal(JsonValueKind.Object, serialized.GetProperty("stateBag").ValueKind);
        Assert.Equal("conversation-42", restored.ConversationId);
        Assert.Equal("chapter <3>", restored.StateBag.GetValue<string>("bookmark"));
        Assert.NotSame(session.StateBag, restored.StateBag);
    }

    /// <summary>
    /// Older snapshots without a state bag restore a usable session; supplied JSON options govern the wire format.
    /// </summary>
    [Fact]
    public async Task DeserializeAndSerializeSession_WithCustomOptions_HonorsOptionsAsync()
    {
        // Arrange
        var agent = new CopilotStudioAgent(CreateTestCopilotClient());
        using var snapshot = JsonDocument.Parse("""{"ServiceSessionId":"previous-conversation"}""");
        var options = new JsonSerializerOptions(CopilotStudioJsonUtilities.DefaultOptions)
        {
            PropertyNameCaseInsensitive = false,
            DefaultIgnoreCondition = JsonIgnoreCondition.Never,
        };

        // Act
        var resumed = Assert.IsType<CopilotStudioAgentSession>(await agent.DeserializeSessionAsync(snapshot.RootElement));
        var fresh = Assert.IsType<CopilotStudioAgentSession>(await agent.DeserializeSessionAsync(snapshot.RootElement, options));
        var serialized = await agent.SerializeSessionAsync(fresh, options);

        // Assert
        Assert.Equal("previous-conversation", resumed.ConversationId);
        Assert.Equal(0, resumed.StateBag.Count);
        Assert.Null(fresh.ConversationId);
        Assert.Equal(JsonValueKind.Null, serialized.GetProperty("serviceSessionId").ValueKind);
    }

    /// <summary>
    /// Session deserialization rejects JSON values that cannot represent a session object.
    /// </summary>
    [Theory]
    [InlineData("null")]
    [InlineData("[]")]
    [InlineData("\"conversation-42\"")]
    public async Task DeserializeSession_NonObjectState_ThrowsArgumentExceptionAsync(string json)
    {
        // Arrange
        var agent = new CopilotStudioAgent(CreateTestCopilotClient());
        using var snapshot = JsonDocument.Parse(json);

        // Act and Assert
        await Assert.ThrowsAsync<ArgumentException>("serializedState", async () => await agent.DeserializeSessionAsync(snapshot.RootElement));
    }

    /// <summary>
    /// Sessions owned by another implementation cannot be persisted or used for Copilot Studio runs.
    /// </summary>
    [Fact]
    public async Task IncompatibleSession_IsRejectedBeforeContactingServiceAsync()
    {
        // Arrange
        var agent = new CopilotStudioAgent(CreateTestCopilotClient());
        var session = new ForeignSession();

        // Act
        var serializationError = await Assert.ThrowsAsync<InvalidOperationException>(async () => await agent.SerializeSessionAsync(session));
        var runError = await Assert.ThrowsAsync<InvalidOperationException>(() => agent.RunAsync("hello", session));
        var streamingError = await Assert.ThrowsAsync<InvalidOperationException>(() => CollectAsync(agent.RunStreamingAsync("hello", session)));

        // Assert
        Assert.Contains(nameof(ForeignSession), serializationError.Message, StringComparison.Ordinal);
        Assert.Contains(nameof(ForeignSession), runError.Message, StringComparison.Ordinal);
        Assert.Contains(nameof(ForeignSession), streamingError.Message, StringComparison.Ordinal);
    }

    /// <summary>
    /// Both run modes start a conversation only once and reuse it for subsequent turns.
    /// </summary>
    [Theory]
    [InlineData(false, "message")]
    [InlineData(true, "typing")]
    public async Task Run_StartsAndReusesConversationAsync(bool streaming, string activityType)
    {
        // Arrange
        using var start = CreateActivityResponse("""{"type":"event","conversation":{"id":"conversation-42"}}""");
        using var answer = CreateTurnResponse(activityType, "first answer", "answer-1");
        using var followUp = CreateTurnResponse(activityType, "second answer", "answer-2");
        var responses = new Queue<HttpResponseMessage>([start, answer, followUp]);
        var requests = new List<(Uri Uri, string Body)>();
        var handler = new Mock<HttpMessageHandler>(MockBehavior.Strict);
        handler.Protected()
            .Setup<Task<HttpResponseMessage>>("SendAsync", ItExpr.IsAny<HttpRequestMessage>(), ItExpr.IsAny<CancellationToken>())
            .Returns(async (HttpRequestMessage request, CancellationToken cancellationToken) =>
            {
#if NET
                var body = await request.Content!.ReadAsStringAsync(cancellationToken);
#else
                var body = await request.Content!.ReadAsStringAsync();
#endif
                requests.Add((request.RequestUri!, body));
                return responses.Dequeue();
            });
        using var httpClient = new HttpClient(handler.Object, disposeHandler: false);
        var factory = new Mock<IHttpClientFactory>();
        factory.Setup(f => f.CreateClient(It.IsAny<string>())).Returns(httpClient);
        var settings = new ConnectionSettings { DirectConnectUrl = "https://copilot.example.test" };
        var agent = new CopilotStudioAgent(new CopilotClient(settings, factory.Object, NullLogger.Instance, "test-client"));
        var session = Assert.IsType<CopilotStudioAgentSession>(await agent.CreateSessionAsync());
        ChatMessage[] messages = [new(ChatRole.User, "first line"), new(ChatRole.User, "second line")];

        // Act
        var first = await RunTurnAsync(agent, session, messages, streaming);
        var second = await RunTurnAsync(agent, session, [new ChatMessage(ChatRole.User, "follow up")], streaming);

        // Assert
        Assert.Equal(("first answer", "answer-1", ChatFinishReason.Stop), first);
        Assert.Equal(("second answer", "answer-2", ChatFinishReason.Stop), second);
        Assert.Equal("conversation-42", session.ConversationId);
        Assert.Equal(3, requests.Count);
        Assert.Contains("conversation-42", requests[1].Uri.AbsolutePath, StringComparison.Ordinal);
        Assert.Equal(requests[1].Uri, requests[2].Uri);
        Assert.Contains("first line\\nsecond line", requests[1].Body, StringComparison.Ordinal);
        Assert.Contains("follow up", requests[2].Body, StringComparison.Ordinal);
    }

    private static HttpResponseMessage CreateTurnResponse(string type, string text, string id) =>
        CreateActivityResponse($$$"""{"type":"{{{type}}}","text":"{{{text}}}","id":"{{{id}}}","conversation":{"id":"conversation-42"}}""");

    private static HttpResponseMessage CreateActivityResponse(string json)
    {
        var content = new ByteArrayContent(Encoding.UTF8.GetBytes($"event: activity\ndata: {json}\n\n"));
        content.Headers.ContentType = new MediaTypeHeaderValue("text/event-stream");
        return new HttpResponseMessage(HttpStatusCode.OK) { Content = content };
    }

    private static async Task<(string Text, string? ResponseId, ChatFinishReason? FinishReason)> RunTurnAsync(
        CopilotStudioAgent agent, AgentSession session, IEnumerable<ChatMessage> messages, bool streaming)
    {
        if (streaming)
        {
            var update = Assert.Single(await CollectAsync(agent.RunStreamingAsync(messages, session)));
            return (update.Text, update.ResponseId, update.FinishReason);
        }

        var response = await agent.RunAsync(messages, session);
        return (response.Text, response.ResponseId, response.FinishReason);
    }

    #region Metadata Mapping Tests

    /// <summary>
    /// Verify that <see cref="ActivityProcessor"/> maps the available <see cref="IActivity"/> fields,
    /// including the timestamp, onto the resulting <see cref="ChatMessage"/> in the non-streaming path.
    /// </summary>
    [Fact]
    public async Task ProcessActivity_NonStreaming_MapsActivityMetadataToChatMessageAsync()
    {
        // Arrange
        var timestamp = new DateTimeOffset(2026, 1, 2, 3, 4, 5, TimeSpan.Zero);
        using var channelIdDocument = JsonDocument.Parse("\"webchat\"");
        var properties = new Dictionary<string, JsonElement> { ["channelId"] = channelIdDocument.RootElement.Clone() };
        IActivity activity = CreateActivity("message", "Hello", "activity-1", timestamp, "bot", properties);

        // Act
        var messages = await CollectAsync(ActivityProcessor.ProcessActivityAsync(ToAsyncEnumerableAsync(activity), streaming: false, NullLogger.Instance));

        // Assert
        var message = Assert.Single(messages);
        Assert.Equal("activity-1", message.MessageId);
        Assert.Equal("bot", message.AuthorName);
        Assert.Equal(timestamp, message.CreatedAt);
        Assert.Same(activity, message.RawRepresentation);
        Assert.NotNull(message.AdditionalProperties);
        Assert.True(message.AdditionalProperties.ContainsKey("channelId"));
    }

    /// <summary>
    /// Verify that an activity without extra properties does not allocate an empty additional-properties bag.
    /// </summary>
    [Fact]
    public async Task ProcessActivity_NoActivityProperties_LeavesAdditionalPropertiesNullAsync()
    {
        // Arrange
        var timestamp = new DateTimeOffset(2026, 1, 2, 3, 4, 5, TimeSpan.Zero);
        IActivity activity = CreateActivity("message", "Hello", "activity-1", timestamp, "bot");

        // Act
        var messages = await CollectAsync(ActivityProcessor.ProcessActivityAsync(ToAsyncEnumerableAsync(activity), streaming: false, NullLogger.Instance));

        // Assert
        var message = Assert.Single(messages);
        Assert.Null(message.AdditionalProperties);
    }

    /// <summary>
    /// Only text from the expected activity type is forwarded; nonblank unexpected activities are logged.
    /// </summary>
    [Theory]
    [InlineData(false, true, "message", "typing")]
    [InlineData(true, false, "typing", "message")]
    public async Task ProcessActivity_FiltersActivitiesAndWarnsWhenEnabledAsync(bool streaming, bool warningsEnabled, string acceptedType, string ignoredType)
    {
        // Arrange
        var log = new Mock<ILogger>();
        log.Setup(l => l.IsEnabled(LogLevel.Warning)).Returns(warningsEnabled);
        var activities = ToAsyncEnumerableAsync<IActivity>(
            new Activity { Type = acceptedType, Text = " \t" },
            new Activity { Type = ignoredType, Text = "other mode" },
            new Activity { Type = acceptedType, Text = "answer", Properties = new Dictionary<string, JsonElement>() });

        // Act
        var messages = await CollectAsync(ActivityProcessor.ProcessActivityAsync(activities, streaming, log.Object));

        // Assert
        var message = Assert.Single(messages);
        Assert.Equal("answer", message.Text);
        Assert.Null(message.AuthorName);
        Assert.Null(message.AdditionalProperties);
        var logEntries = log.Invocations.Where(i => string.Equals(i.Method.Name, nameof(ILogger.Log), StringComparison.Ordinal));
        if (warningsEnabled)
        {
            var entry = Assert.Single(logEntries);
            Assert.Equal(LogLevel.Warning, entry.Arguments[0]);
            Assert.Equal($"Unknown activity type '{ignoredType}' received.", entry.Arguments[2]?.ToString());
        }
        else
        {
            Assert.Empty(logEntries);
        }
    }

    /// <summary>
    /// Verify that the streaming path also maps the activity timestamp onto the <see cref="ChatMessage"/>.
    /// </summary>
    [Fact]
    public async Task ProcessActivity_Streaming_MapsActivityMetadataToChatMessageAsync()
    {
        // Arrange
        var timestamp = new DateTimeOffset(2026, 1, 2, 3, 4, 5, TimeSpan.Zero);
        IActivity activity = CreateActivity("typing", "partial", "activity-2", timestamp, "bot");

        // Act
        var messages = await CollectAsync(ActivityProcessor.ProcessActivityAsync(ToAsyncEnumerableAsync(activity), streaming: true, NullLogger.Instance));

        // Assert
        var message = Assert.Single(messages);
        Assert.Equal("activity-2", message.MessageId);
        Assert.Equal(timestamp, message.CreatedAt);
        Assert.Same(activity, message.RawRepresentation);
    }

    /// <summary>
    /// Verify that the non-streaming response carries the response-level metadata expected by consumers.
    /// </summary>
    [Fact]
    public void CreateAgentResponse_PopulatesResponseMetadata()
    {
        // Arrange
        var timestamp = new DateTimeOffset(2026, 1, 2, 3, 4, 5, TimeSpan.Zero);
        var rawActivity = new object();
        var additionalProperties = new AdditionalPropertiesDictionary { ["key"] = "value" };
        var message = new ChatMessage(ChatRole.Assistant, "Hi")
        {
            MessageId = "msg-1",
            CreatedAt = timestamp,
            RawRepresentation = rawActivity,
            AdditionalProperties = additionalProperties,
        };

        // Act
        var response = CopilotStudioAgent.CreateAgentResponse([message], "agent-1");

        // Assert
        Assert.Equal("agent-1", response.AgentId);
        Assert.Equal("msg-1", response.ResponseId);
        Assert.Equal(timestamp, response.CreatedAt);
        Assert.Equal(ChatFinishReason.Stop, response.FinishReason);
        Assert.Same(rawActivity, response.RawRepresentation);
        Assert.Same(additionalProperties, response.AdditionalProperties);
        Assert.Same(message, Assert.Single(response.Messages));
    }

    /// <summary>
    /// Verify that an empty response still reports a successful completion without throwing.
    /// </summary>
    [Fact]
    public void CreateAgentResponse_NoMessages_ReportsSuccessfulCompletion()
    {
        // Act
        var response = CopilotStudioAgent.CreateAgentResponse([], "agent-1");

        // Assert
        Assert.Equal("agent-1", response.AgentId);
        Assert.Equal(ChatFinishReason.Stop, response.FinishReason);
        Assert.Null(response.ResponseId);
        Assert.Null(response.CreatedAt);
    }

    /// <summary>
    /// Verify that streaming updates carry per-update metadata and that the terminal update alone reports a finish reason.
    /// </summary>
    [Fact]
    public async Task CreateAgentResponseUpdates_SetsFinishReasonOnTerminalUpdateOnlyAsync()
    {
        // Arrange
        var firstTimestamp = new DateTimeOffset(2026, 1, 2, 3, 4, 5, TimeSpan.Zero);
        var secondTimestamp = firstTimestamp.AddSeconds(1);
        var rawActivity = new object();
        var additionalProperties = new AdditionalPropertiesDictionary { ["key"] = "value" };
        var first = new ChatMessage(ChatRole.Assistant, "part 1") { MessageId = "m1", CreatedAt = firstTimestamp };
        var second = new ChatMessage(ChatRole.Assistant, "part 2")
        {
            MessageId = "m2",
            CreatedAt = secondTimestamp,
            AuthorName = "bot",
            RawRepresentation = rawActivity,
            AdditionalProperties = additionalProperties,
        };

        // Act
        var updates = await CollectAsync(CopilotStudioAgent.CreateAgentResponseUpdatesAsync(ToAsyncEnumerableAsync(first, second), "agent-1"));

        // Assert
        Assert.Equal(2, updates.Count);
        Assert.Equal("agent-1", updates[0].AgentId);
        Assert.Equal("m1", updates[0].MessageId);
        Assert.Equal(firstTimestamp, updates[0].CreatedAt);
        Assert.Null(updates[0].FinishReason);
        Assert.Equal("m2", updates[1].MessageId);
        Assert.Equal("m2", updates[1].ResponseId);
        Assert.Equal("bot", updates[1].AuthorName);
        Assert.Equal(secondTimestamp, updates[1].CreatedAt);
        Assert.Same(rawActivity, updates[1].RawRepresentation);
        Assert.Same(additionalProperties, updates[1].AdditionalProperties);
        Assert.Equal(ChatFinishReason.Stop, updates[1].FinishReason);
    }

    /// <summary>
    /// Verify that content already received before the source stream faults is still emitted (without a finish
    /// reason) and that the original exception propagates, preserving the pre-existing streaming behavior.
    /// </summary>
    [Fact]
    public async Task CreateAgentResponseUpdates_SourceFaultsMidStream_EmitsReceivedContentThenThrowsAsync()
    {
        // Arrange
        var message = new ChatMessage(ChatRole.Assistant, "partial") { MessageId = "m1" };
        var boom = new InvalidOperationException("stream failed");
        var updates = new List<AgentResponseUpdate>();

        // Act
        var thrown = await Assert.ThrowsAsync<InvalidOperationException>(async () =>
        {
            await foreach (var update in CopilotStudioAgent.CreateAgentResponseUpdatesAsync(ThrowAfterAsync(message, boom), "agent-1"))
            {
                updates.Add(update);
            }
        });

        // Assert
        Assert.Same(boom, thrown);
        var emitted = Assert.Single(updates);
        Assert.Equal("m1", emitted.MessageId);
        Assert.Null(emitted.FinishReason);
    }

    /// <summary>
    /// Verifies that a cleanup error cannot mask the original read error and still surfaces on its own.
    /// </summary>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task CreateAgentResponseUpdates_WhenSourceDisposalFails_PropagatesPrimaryFailureAsync(bool readFails)
    {
        // Arrange
        var readFailure = new InvalidOperationException("reading the stream failed");
        var disposalFailure = new InvalidOperationException("closing the stream failed");
        var enumerator = new Mock<IAsyncEnumerator<ChatMessage>>(MockBehavior.Strict);
        enumerator.Setup(e => e.MoveNextAsync())
            .Returns(() => readFails ? new ValueTask<bool>(Task.FromException<bool>(readFailure)) : new ValueTask<bool>(false));
        enumerator.Setup(e => e.DisposeAsync()).Returns(new ValueTask(Task.FromException(disposalFailure)));
        var source = new Mock<IAsyncEnumerable<ChatMessage>>(MockBehavior.Strict);
        source.Setup(s => s.GetAsyncEnumerator(It.IsAny<CancellationToken>())).Returns(enumerator.Object);

        // Act
        var thrown = await Assert.ThrowsAsync<InvalidOperationException>(
            () => CollectAsync(CopilotStudioAgent.CreateAgentResponseUpdatesAsync(source.Object, "agent-1")));

        // Assert
        Assert.Same(readFails ? readFailure : disposalFailure, thrown);
        enumerator.Verify(e => e.DisposeAsync(), Times.Once);
    }

    /// <summary>
    /// Verify that a single streaming update is treated as the terminal update.
    /// </summary>
    [Fact]
    public async Task CreateAgentResponseUpdates_SingleMessage_SetsFinishReasonAsync()
    {
        // Arrange
        var message = new ChatMessage(ChatRole.Assistant, "only") { MessageId = "m1" };

        // Act
        var updates = await CollectAsync(CopilotStudioAgent.CreateAgentResponseUpdatesAsync(ToAsyncEnumerableAsync(message), "agent-1"));

        // Assert
        var update = Assert.Single(updates);
        Assert.Equal(ChatFinishReason.Stop, update.FinishReason);
    }

    private static IActivity CreateActivity(string type, string text, string id, DateTimeOffset timestamp, string authorName, IDictionary<string, JsonElement>? properties = null)
    {
        var activity = new Mock<IActivity>();
        activity.SetupGet(a => a.Type).Returns(type);
        activity.SetupGet(a => a.Text).Returns(text);
        activity.SetupGet(a => a.Id).Returns(id);
        activity.SetupGet(a => a.Timestamp).Returns(timestamp);
        activity.SetupGet(a => a.From).Returns(new ChannelAccount { Name = authorName });
        activity.SetupGet(a => a.Properties).Returns(properties!);
        return activity.Object;
    }

    private static async IAsyncEnumerable<ChatMessage> ThrowAfterAsync(ChatMessage message, Exception exception)
    {
        yield return message;
        await Task.CompletedTask;
        throw exception;
    }

    private static async IAsyncEnumerable<T> ToAsyncEnumerableAsync<T>(params T[] items)
    {
        foreach (var item in items)
        {
            yield return item;
        }

        await Task.CompletedTask;
    }

    private static async Task<List<T>> CollectAsync<T>(IAsyncEnumerable<T> source)
    {
        var items = new List<T>();
        await foreach (var item in source)
        {
            items.Add(item);
        }

        return items;
    }

    private sealed class ForeignSession : AgentSession;

    #endregion
}
