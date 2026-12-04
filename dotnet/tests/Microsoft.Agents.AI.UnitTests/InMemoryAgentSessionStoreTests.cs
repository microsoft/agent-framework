// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.UnitTests;

/// <summary>
/// Unit tests for <see cref="InMemoryAgentSessionStore"/>.
/// </summary>
public class InMemoryAgentSessionStoreTests
{
    [Fact]
    public async Task GetSessionAsync_MissingSession_ReturnsNullAsync()
    {
        // Arrange
        var store = new InMemoryAgentSessionStore();
        var agent = new Mock<AIAgent>();

        // Act
        AgentSession? session = await store.GetSessionAsync(agent.Object, new AgentSessionStoreKey("missing"));

        // Assert
        Assert.Null(session);
    }

    [Fact]
    public async Task GetSessionAsync_ReturnsIndependentSnapshot_ForConcurrentBranchesAsync()
    {
        // Arrange: a real agent so the store round-trips the session through genuine serialize/deserialize,
        // and a stored session that carries some state to copy.
        AIAgent agent = new ChatClientAgent(new NotInvokedChatClient(), name: "assistant");
        var store = new InMemoryAgentSessionStore();
        var key = new AgentSessionStoreKey("s1").WithPartition("user", "user-1");

        AgentSession original = await agent.CreateSessionAsync();
        original.StateBag.SetValue("marker", "v1");
        await store.SaveSessionAsync(agent, key, original);

        // Act: two concurrent branches read the same stored id.
        AgentSession? branchA = await store.GetSessionAsync(agent, key);
        AgentSession? branchB = await store.GetSessionAsync(agent, key);

        // Assert: each branch is an independent instance carrying the same content.
        Assert.NotNull(branchA);
        Assert.NotNull(branchB);
        Assert.NotSame(branchA, branchB);
        Assert.Equal("v1", branchA.StateBag.GetValue<string>("marker"));
        Assert.Equal("v1", branchB.StateBag.GetValue<string>("marker"));

        // Mutating one branch must not affect the other branch or the stored snapshot.
        branchA.StateBag.SetValue("marker", "mutated");
        Assert.Equal("v1", branchB.StateBag.GetValue<string>("marker"));

        AgentSession? branchC = await store.GetSessionAsync(agent, key);
        Assert.NotNull(branchC);
        Assert.Equal("v1", branchC.StateBag.GetValue<string>("marker"));
    }

    [Fact]
    public async Task GetSessionAsync_DifferentUsers_AreIsolatedAsync()
    {
        // Arrange
        AIAgent agent = new ChatClientAgent(new NotInvokedChatClient(), name: "assistant");
        var store = new InMemoryAgentSessionStore();
        var tenantKey = new AgentSessionStoreKey("s1").WithPartition("tenant", "tenant-1");
        var user1Key = tenantKey.WithPartition("user", "user-1");
        var user2Key = tenantKey.WithPartition("user", "user-2");
        AgentSession session = await agent.CreateSessionAsync();
        session.StateBag.SetValue("marker", "user-1");
        await store.SaveSessionAsync(agent, user1Key, session);

        // Act
        AgentSession? matchingUser = await store.GetSessionAsync(
            agent,
            new AgentSessionStoreKey("s1").WithPartition("user", "user-1").WithPartition("tenant", "tenant-1"));
        AgentSession? differentUser = await store.GetSessionAsync(agent, user2Key);
        AgentSession? differentTenant = await store.GetSessionAsync(agent, user1Key.WithPartition("tenant", "tenant-2"));

        // Assert
        Assert.NotNull(matchingUser);
        Assert.Equal("user-1", matchingUser.StateBag.GetValue<string>("marker"));
        Assert.Null(differentUser);
        Assert.Null(differentTenant);
    }

    [Fact]
    public async Task GetSessionAsync_SameAgentIdPartition_RestoresAcrossDifferentAgentInstancesAsync()
    {
        // Arrange
        var store = new InMemoryAgentSessionStore();
        var firstAgent = new ChatClientAgent(new NotInvokedChatClient(), name: "first-instance");
        var secondAgent = new ChatClientAgent(new NotInvokedChatClient(), name: "second-instance");
        var key = new AgentSessionStoreKey("session-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, "registered-agent");
        AgentSession session = await firstAgent.CreateSessionAsync();
        session.StateBag.SetValue("marker", "persisted");
        await store.SaveSessionAsync(firstAgent, key, session);

        // Act
        AgentSession restored = await store.GetOrCreateSessionAsync(secondAgent, key);
        AgentSession? otherAgent = await store.GetSessionAsync(
            secondAgent,
            new AgentSessionStoreKey("session-1").WithPartition(AgentSessionStoreKey.AgentIdPartitionName, "other-agent"));

        // Assert
        Assert.Equal("persisted", restored.StateBag.GetValue<string>("marker"));
        Assert.Null(otherAgent);
    }

    [Fact]
    public async Task SaveSessionAsync_SameKeyFromDifferentAgent_OverwritesSnapshotAsync()
    {
        // Arrange
        var store = new InMemoryAgentSessionStore();
        var firstAgent = new ChatClientAgent(new NotInvokedChatClient(), name: "first-agent");
        var secondAgent = new ChatClientAgent(new NotInvokedChatClient(), name: "second-agent");
        var key = new AgentSessionStoreKey("shared-session");
        AgentSession original = await firstAgent.CreateSessionAsync();
        original.StateBag.SetValue("marker", "original");
        await store.SaveSessionAsync(firstAgent, key, original);
        AgentSession replacement = await secondAgent.CreateSessionAsync();
        replacement.StateBag.SetValue("marker", "replacement");

        // Act
        await store.SaveSessionAsync(secondAgent, key, replacement);
        replacement.StateBag.SetValue("marker", "not-saved");
        AgentSession? restored = await store.GetSessionAsync(firstAgent, key);

        // Assert
        Assert.NotNull(restored);
        Assert.Equal("replacement", restored.StateBag.GetValue<string>("marker"));
    }

    [Fact]
    public async Task DeleteSessionAsync_RemovesStoredSessionAsync()
    {
        // Arrange
        AIAgent agent = new ChatClientAgent(new NotInvokedChatClient(), name: "assistant");
        var store = new InMemoryAgentSessionStore();
        var key = new AgentSessionStoreKey("s1").WithPartition("user", "user-1");
        var otherKey = new AgentSessionStoreKey("s1").WithPartition("user", "user-2");
        await store.SaveSessionAsync(agent, key, await agent.CreateSessionAsync());
        await store.SaveSessionAsync(agent, otherKey, await agent.CreateSessionAsync());

        // Act
        await store.DeleteSessionAsync(agent, key);

        // Assert
        Assert.Null(await store.GetSessionAsync(agent, key));
        Assert.NotNull(await store.GetSessionAsync(agent, otherKey));
    }

    [Fact]
    public async Task DeleteSessionAsync_MissingSession_DoesNotThrowAsync()
    {
        // Arrange
        var store = new InMemoryAgentSessionStore();

        // Act and assert
        await store.DeleteSessionAsync(new Mock<AIAgent>().Object, new AgentSessionStoreKey("missing"));
    }

    // A chat client that is never invoked: these tests only create, serialize, and deserialize sessions.
    private sealed class NotInvokedChatClient : IChatClient
    {
        public Task<ChatResponse> GetResponseAsync(IEnumerable<ChatMessage> messages, ChatOptions? options = null, CancellationToken cancellationToken = default)
            => throw new NotImplementedException();

        public IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(IEnumerable<ChatMessage> messages, ChatOptions? options = null, CancellationToken cancellationToken = default)
            => throw new NotImplementedException();

        public object? GetService(Type serviceType, object? serviceKey = null) => null;

        public void Dispose()
        {
        }
    }
}
