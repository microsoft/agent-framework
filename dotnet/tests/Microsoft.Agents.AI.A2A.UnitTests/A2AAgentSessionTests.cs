// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading.Tasks;
using A2A;
using Moq;
using TaskState = A2A.TaskState;

namespace Microsoft.Agents.AI.A2A.UnitTests;

/// <summary>
/// Unit tests for the <see cref="A2AAgentSession"/> class.
/// </summary>
public sealed class A2AAgentSessionTests
{
    [Fact]
    public async Task SerializeAndDeserializeSessionAsync_PreservesPendingTaskAndStateBagAsync()
    {
        // Arrange
        var agent = new A2AAgent(Mock.Of<IA2AClient>());
        var originalSession = new A2AAgentSession { ContextId = "ctx-1", TaskId = "task-1", TaskState = TaskState.InputRequired };
        originalSession.StateBag.SetValue("destination", "Seattle");

        // Act
        var serialized = await agent.SerializeSessionAsync(originalSession);
        var restored = await agent.DeserializeSessionAsync(serialized);

        // Assert
        var session = Assert.IsType<A2AAgentSession>(restored);
        Assert.Equal("ctx-1", session.ContextId);
        Assert.Equal("task-1", session.TaskId);
        Assert.Equal(TaskState.InputRequired, session.TaskState);
        Assert.True(session.StateBag.TryGetValue<string>("destination", out var destination));
        Assert.Equal("Seattle", destination);
    }

    [Fact]
    public async Task SerializeAndDeserializeSessionAsync_PreservesContextWithoutPendingTaskAsync()
    {
        // Arrange
        var agent = new A2AAgent(Mock.Of<IA2AClient>());
        using var snapshot = JsonDocument.Parse("""{"contextId":"ctx-1"}""");
        var options = new JsonSerializerOptions(A2AJsonUtilities.DefaultOptions)
        {
            DefaultIgnoreCondition = JsonIgnoreCondition.Never
        };

        // Act
        var restored = await agent.DeserializeSessionAsync(snapshot.RootElement, options);
        restored.StateBag.SetValue("destination", "Seattle");
        var serialized = await agent.SerializeSessionAsync(restored, options);
        var session = Assert.IsType<A2AAgentSession>(await agent.DeserializeSessionAsync(serialized, options));

        // Assert
        Assert.Equal("ctx-1", session.ContextId);
        Assert.Equal(JsonValueKind.Null, serialized.GetProperty("taskId").ValueKind);
        Assert.Equal(JsonValueKind.Null, serialized.GetProperty("taskState").ValueKind);
        Assert.True(session.StateBag.TryGetValue<string>("destination", out var destination));
        Assert.Equal("Seattle", destination);
    }

    /// <summary>A non-object snapshot is rejected rather than being mistaken for a fresh A2A session.</summary>
    [Theory]
    [InlineData("null")]
    [InlineData("[]")]
    public async Task DeserializeSessionAsync_RejectsNonObjectSnapshotAsync(string json)
    {
        // Arrange
        var agent = new A2AAgent(Mock.Of<IA2AClient>());
        using var snapshot = JsonDocument.Parse(json);

        // Act
        var exception = await Assert.ThrowsAsync<ArgumentException>("serializedState",
            () => agent.DeserializeSessionAsync(snapshot.RootElement).AsTask());

        // Assert
        Assert.Contains("must be a JSON object", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void Constructor_RoundTrip_SerializationPreservesState()
    {
        // Arrange
        const string ContextId = "context-rt-001";
        const string TaskId = "task-rt-002";

        A2AAgentSession originalSession = new() { ContextId = ContextId, TaskId = TaskId };

        // Act
        JsonElement serialized = originalSession.Serialize();

        A2AAgentSession deserializedSession = A2AAgentSession.Deserialize(serialized);

        // Assert
        Assert.Equal(originalSession.ContextId, deserializedSession.ContextId);
        Assert.Equal(originalSession.TaskId, deserializedSession.TaskId);
    }

    [Fact]
    public void Constructor_RoundTrip_SerializationPreservesStateBag()
    {
        // Arrange
        A2AAgentSession originalSession = new() { ContextId = "ctx-1", TaskId = "task-1" };
        originalSession.StateBag.SetValue("testKey", "testValue");

        // Act
        JsonElement serialized = originalSession.Serialize();
        A2AAgentSession deserializedSession = A2AAgentSession.Deserialize(serialized);

        // Assert
        Assert.Equal("ctx-1", deserializedSession.ContextId);
        Assert.Equal("task-1", deserializedSession.TaskId);
        Assert.True(deserializedSession.StateBag.TryGetValue<string>("testKey", out var value));
        Assert.Equal("testValue", value);
    }
}
