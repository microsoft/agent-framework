// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Azure;
using Azure.AI.AgentServer.Core.Storage;
using Microsoft.Agents.AI.Foundry.Hosting;
using Microsoft.Extensions.Logging;

namespace Microsoft.Agents.AI.Foundry.UnitTests.Hosting;

public sealed class FoundryAgentSessionStoreTests
{
    [Fact]
    public async Task SaveAndGetSessionAsync_AgentIdOnlyKey_UsesAgentComponentWithoutPartitionsAsync()
    {
        // Arrange: the agentId partition becomes the agent component, so the encoding matches earlier releases.
        var backing = new FakeStateStore();
        var store = NewStore(backing);
        var agent = new TestAgent("{\"foo\":7}", name: "Concierge");
        var key = Key("conv-1");

        // Act
        await store.SaveSessionAsync(agent, key, new TestSession());
        var session = await store.GetSessionAsync(agent, key);
        var partitionedSession = await store.GetSessionAsync(agent, key.WithPartition("user", "alice"));

        // Assert
        Assert.NotNull(session);
        Assert.Null(partitionedSession);
        Assert.Equal(7, agent.LastDeserialized!.Value.GetProperty("foo").GetInt32());
        var item = Assert.Single(backing.Items);
        Assert.Equal("\"a14:name:Concierge|s6:conv-1\"", item["key"].ToString());
    }

    [Fact]
    public async Task SaveSessionAsync_ThenGetSessionAsync_RoundTripsAsync()
    {
        // Arrange
        var backing = new FakeStateStore();
        var store = NewStore(backing);
        var agent = new TestAgent("{\"foo\":7}", name: "Concierge");
        var key = Key("round-trip", "user", "alice");

        // Act
        await store.SaveSessionAsync(agent, key, new TestSession());
        var session = await store.GetSessionAsync(agent, key);

        // Assert
        Assert.NotNull(session);
        Assert.Equal(1, agent.SerializeCalls);
        Assert.Equal(1, agent.DeserializeCalls);
        Assert.Equal(7, agent.LastDeserialized!.Value.GetProperty("foo").GetInt32());
    }

    [Fact]
    public async Task SaveSessionAsync_StoresReadableLogicalKeyAlongsideTheSessionAsync()
    {
        // Arrange
        var backing = new FakeStateStore();
        var store = NewStore(backing);
        var agent = new TestAgent(name: "Concierge");
        var key = Key("conv-1", "user", "alice");

        // Act
        await store.SaveSessionAsync(agent, key, new TestSession());

        // Assert: the item body keeps the readable key so a stored item can be traced back.
        var item = Assert.Single(backing.Items);
        Assert.Equal("\"a14:name:Concierge|s6:conv-1|n4:user|v5:alice\"", item["key"].ToString());
    }

    [Fact]
    public async Task GetSessionAsync_NothingStored_ReturnsNullAsync()
    {
        // Arrange
        var store = NewStore(new FakeStateStore());
        var agent = new TestAgent(name: "Concierge");

        // Act
        var session = await store.GetSessionAsync(agent, Key("conv-1"));

        // Assert
        Assert.Null(session);
        Assert.Equal(0, agent.CreateCalls);
        Assert.Equal(0, agent.DeserializeCalls);
    }

    /// <summary>An item without session bytes cannot be resumed, but it does not prevent starting a fresh session.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task GetOrCreateSessionAsync_ItemWithoutSessionBytes_CreatesFreshSessionAsync(bool includeEmptyField)
    {
        // Arrange
        var backing = new FakeStateStore();
        var store = NewStore(backing);
        var agent = new TestAgent(name: "Concierge");
        var key = Key("incomplete-session");
        await store.SaveSessionAsync(agent, key, new TestSession());
        var item = Assert.Single(backing.Items);
        if (includeEmptyField)
        {
            item["session"] = BinaryData.FromBytes(ReadOnlyMemory<byte>.Empty);
        }
        else
        {
            Assert.True(item.Remove("session"));
        }

        // Act
        var session = await store.GetOrCreateSessionAsync(agent, key);

        // Assert
        Assert.IsType<TestSession>(session);
        Assert.Equal(1, agent.CreateCalls);
        Assert.Equal(0, agent.DeserializeCalls);
    }

    [Fact]
    public async Task GetOrCreateSessionAsync_NothingStored_ReturnsFreshSessionFromAgentAsync()
    {
        // Arrange
        var store = NewStore(new FakeStateStore());
        var agent = new TestAgent(name: "Concierge");

        // Act
        var session = await store.GetOrCreateSessionAsync(agent, Key("conv-1"));

        // Assert
        Assert.NotNull(session);
        Assert.Equal(1, agent.CreateCalls);
        Assert.Equal(0, agent.DeserializeCalls);
    }

    [Fact]
    public async Task GetSessionAsync_DifferentUser_DoesNotReadAnotherUsersSessionAsync()
    {
        // Arrange: Alice saves under the conversation id Bob will forge.
        var store = NewStore(new FakeStateStore());
        var agent = new TestAgent("{\"secret\":\"alice-only\"}", name: "Concierge");
        await store.SaveSessionAsync(agent, Key("shared-conv", "user", "alice"), new TestSession());

        // Act
        var bobSession = await store.GetSessionAsync(agent, Key("shared-conv", "user", "bob"));

        // Assert
        Assert.Null(bobSession);
        Assert.Equal(0, agent.DeserializeCalls);
    }

    [Fact]
    public async Task GetSessionAsync_DifferentAgent_DoesNotReadAnotherAgentsSessionAsync()
    {
        // Arrange: one container hosts several keyed agents that must not collide on a shared id.
        var backing = new FakeStateStore();
        var store = NewStore(backing);
        var concierge = new TestAgent("{\"owner\":\"concierge\"}", name: "Concierge");
        var researcher = new TestAgent(name: "Researcher");
        await store.SaveSessionAsync(concierge, Key("shared-conv", "user", "alice"), new TestSession());

        // Act
        var otherSession = await store.GetSessionAsync(researcher, Key("shared-conv", "user", "alice", "name:Researcher"));

        // Assert
        Assert.Null(otherSession);
        Assert.Equal(0, researcher.DeserializeCalls);
    }

    [Fact]
    public async Task GetSessionAsync_DifferentAgentIdPartition_DoesNotReadAnotherAgentsSessionAsync()
    {
        // Arrange: both agents are unnamed, so the agentId partition on the key is the only thing that
        // separates their sessions.
        var backing = new FakeStateStore();
        var store = NewStore(backing);
        var billing = new TestAgent("{\"owner\":\"billing\"}");
        var support = new TestAgent();
        await store.SaveSessionAsync(billing, Key("shared-conv", "user", "alice", "key:billing"), new TestSession());

        // Act
        var supportSession = await store.GetSessionAsync(support, Key("shared-conv", "user", "alice", "key:support"));

        // Assert
        Assert.Null(supportSession);
        Assert.Equal(0, support.DeserializeCalls);
    }

    [Fact]
    public async Task GetSessionAsync_SessionSavedUnderLegacyKeyIdentity_IsReadForTheAgentWithThatNameAsync()
    {
        // Arrange: a release through 1.28.0 saved this agent's session under its keyed registration.
        var backing = new FakeStateStore();
        var store = NewStore(backing);
        var legacyAgent = new TestAgent("{\"owner\":\"legacy\"}", name: "Concierge");
        var agent = new TestAgent(name: "Concierge");
        var key = Key("conv-1", "user", "alice");
        await store.SaveSessionAsync(legacyAgent, LegacyKey(key, "key:Concierge"), new TestSession());

        // Act
        var session = await store.GetSessionAsync(agent, key);

        // Assert
        Assert.NotNull(session);
        Assert.Equal("legacy", agent.LastDeserialized!.Value.GetProperty("owner").GetString());
    }

    [Fact]
    public async Task GetSessionAsync_SessionUnderBothIdentities_ReadsTheCurrentOneAsync()
    {
        // Arrange
        var backing = new FakeStateStore();
        var store = NewStore(backing);
        var key = Key("conv-1", "user", "alice");
        await store.SaveSessionAsync(
            new TestAgent("{\"owner\":\"legacy\"}", name: "Concierge"),
            LegacyKey(key, "key:Concierge"),
            new TestSession());
        await store.SaveSessionAsync(new TestAgent("{\"owner\":\"current\"}", name: "Concierge"), key, new TestSession());
        var agent = new TestAgent(name: "Concierge");

        // Act
        var session = await store.GetSessionAsync(agent, key);

        // Assert
        Assert.NotNull(session);
        Assert.Equal(1, agent.DeserializeCalls);
        Assert.Equal("current", agent.LastDeserialized!.Value.GetProperty("owner").GetString());
    }

    [Fact]
    public async Task GetSessionAsync_LegacySessionOfAnotherUser_IsNotReadAsync()
    {
        // Arrange: the legacy read-through keeps the user partition of the request.
        var store = NewStore(new FakeStateStore());
        await store.SaveSessionAsync(
            new TestAgent(name: "Concierge"),
            Key("shared-conv", "user", "alice", "key:Concierge"),
            new TestSession());
        var agent = new TestAgent(name: "Concierge");

        // Act
        var bobSession = await store.GetSessionAsync(agent, Key("shared-conv", "user", "bob"));

        // Assert
        Assert.Null(bobSession);
        Assert.Equal(0, agent.DeserializeCalls);
    }

    [Fact]
    public async Task GetSessionAsync_LegacySessionUnderAnotherKey_IsNotReadAsync()
    {
        // Arrange
        var store = NewStore(new FakeStateStore());
        var key = Key("conv-1", "user", "alice");
        await store.SaveSessionAsync(
            new TestAgent(name: "Billing"),
            LegacyKey(key, "key:Billing"),
            new TestSession());
        var agent = new TestAgent(name: "Concierge");

        // Act
        var session = await store.GetSessionAsync(agent, key);

        // Assert
        Assert.Null(session);
        Assert.Equal(0, agent.DeserializeCalls);
    }

    [Fact]
    public async Task GetSessionAsync_AgentWithKeyIdentity_DoesNotReadAnyOtherIdentityAsync()
    {
        // Arrange: only a name identity has a legacy counterpart, so a key identity reads only itself.
        var store = NewStore(new FakeStateStore());
        var key = Key("conv-1", "user", "alice");
        await store.SaveSessionAsync(new TestAgent(name: "Concierge"), key, new TestSession());
        var leaf = new TestAgent(name: "Concierge");

        // Act
        var session = await store.GetSessionAsync(leaf, LegacyKey(key, "key:Concierge"));

        // Assert
        Assert.Null(session);
        Assert.Equal(0, leaf.DeserializeCalls);
    }

    [Fact]
    public async Task GetSessionAsync_SessionReadFromLegacyIdentity_LogsAtDebugAsync()
    {
        // Arrange
        var logs = new RecordingLoggerFactory();
        var store = NewStore(new FakeStateStore(), logs);
        var key = Key("conv-1", "user", "alice");
        await store.SaveSessionAsync(
            new TestAgent(name: "Concierge"),
            LegacyKey(key, "key:Concierge"),
            new TestSession());

        // Act
        _ = await store.GetSessionAsync(new TestAgent(name: "Concierge"), key);

        // Assert
        var entry = Assert.Single(logs.Entries);
        Assert.Equal(LogLevel.Debug, entry.Level);
        Assert.Equal("LogSessionReadFromLegacyIdentity", entry.EventId.Name);
        AssertProperty(entry.Properties, "SessionId", "conv-1");
        AssertProperty(entry.Properties, "StoreName", FoundryAgentSessionStore.DefaultStoreName);
    }

    [Fact]
    public async Task SaveSessionAsync_AfterLegacyRead_SavesUnderTheCurrentIdentityAsync()
    {
        // Arrange
        var backing = new FakeStateStore();
        var store = NewStore(backing);
        var key = Key("conv-1", "user", "alice");
        await store.SaveSessionAsync(
            new TestAgent(name: "Concierge"),
            LegacyKey(key, "key:Concierge"),
            new TestSession());
        var agent = new TestAgent(name: "Concierge");
        var session = await store.GetSessionAsync(agent, key);

        // Act
        await store.SaveSessionAsync(agent, key, session!);

        // Assert
        Assert.Equal(
            ["\"a13:key:Concierge|s6:conv-1|n4:user|v5:alice\"", "\"a14:name:Concierge|s6:conv-1|n4:user|v5:alice\""],
            backing.Items.Select(item => item["key"].ToString()).Order(StringComparer.Ordinal));
    }

    [Fact]
    public async Task DeleteSessionAsync_SessionWithLegacyCopy_DeletesBothSoNeitherIsReadAgainAsync()
    {
        // Arrange
        var backing = new FakeStateStore();
        var logs = new RecordingLoggerFactory();
        var store = NewStore(backing, logs);
        var key = Key("conv-1", "user", "alice");
        await store.SaveSessionAsync(
            new TestAgent(name: "Concierge"),
            LegacyKey(key, "key:Concierge"),
            new TestSession());
        var agent = new TestAgent(name: "Concierge");
        await store.SaveSessionAsync(agent, key, new TestSession());

        // Act
        await store.DeleteSessionAsync(agent, key);

        // Assert
        Assert.Empty(backing.Items);
        Assert.Null(await store.GetSessionAsync(agent, key));
        Assert.Empty(logs.Entries);
    }

    [Fact]
    public async Task DeleteSessionAsync_OnlyLegacyCopyStored_DeletesItAsync()
    {
        // Arrange
        var backing = new FakeStateStore();
        var store = NewStore(backing);
        var key = Key("conv-1", "user", "alice");
        await store.SaveSessionAsync(
            new TestAgent(name: "Concierge"),
            LegacyKey(key, "key:Concierge"),
            new TestSession());
        var agent = new TestAgent(name: "Concierge");

        // Act
        await store.DeleteSessionAsync(agent, key);

        // Assert
        Assert.Empty(backing.Items);
        Assert.Null(await store.GetSessionAsync(agent, key));
    }

    [Fact]
    public async Task DeleteSessionAsync_CancelledAfterFirstDelete_KeepsCurrentCopyReadableAsync()
    {
        // Arrange
        using var cancellation = new CancellationTokenSource();
        var backing = new FakeStateStore { AfterDelete = _ => cancellation.Cancel() };
        var store = NewStore(backing);
        var key = Key("conv-1", "user", "alice");
        await store.SaveSessionAsync(
            new TestAgent("{\"owner\":\"legacy\"}", name: "Concierge"),
            LegacyKey(key, "key:Concierge"),
            new TestSession());
        var agent = new TestAgent("{\"owner\":\"current\"}", name: "Concierge");
        await store.SaveSessionAsync(agent, key, new TestSession());

        // Act
        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            async () => await store.DeleteSessionAsync(agent, key, cancellation.Token));
        AgentSession? session = await store.GetSessionAsync(agent, key);

        // Assert: the interrupted delete leaves the authoritative current state, not the legacy fallback.
        Assert.NotNull(session);
        Assert.Equal("current", agent.LastDeserialized!.Value.GetProperty("owner").GetString());
    }

    [Fact]
    public async Task DeleteSessionAsync_LegacyCopyOfAnotherUser_IsKeptAsync()
    {
        // Arrange
        var backing = new FakeStateStore();
        var store = NewStore(backing);
        await store.SaveSessionAsync(
            new TestAgent(name: "Concierge"),
            Key("shared-conv", "user", "bob", "key:Concierge"),
            new TestSession());

        // Act
        await store.DeleteSessionAsync(new TestAgent(name: "Concierge"), Key("shared-conv", "user", "alice"));

        // Assert
        var item = Assert.Single(backing.Items);
        Assert.Equal("\"a13:key:Concierge|s11:shared-conv|n4:user|v3:bob\"", item["key"].ToString());
    }

    [Theory]
    [InlineData("name:Concierge", "key:Concierge")]
    [InlineData("name:a:b", "key:a:b")]
    [InlineData("key:Concierge", null)]
    [InlineData("default", null)]
    [InlineData("id:123", null)]
    public void GetLegacy_OnlyANameIdentityHasALegacyCounterpart(string identity, string? expected)
    {
        // Act
        string? legacy = FoundrySessionIdentity.GetLegacy(identity);

        // Assert
        Assert.Equal(expected, legacy);
    }

    [Fact]
    public async Task SaveSessionAsync_KeyWithoutAgentId_ThrowsAsync()
    {
        // Arrange
        var store = NewStore(new FakeStateStore());
        var agent = new TestAgent();

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(
            async () => await store.SaveSessionAsync(agent, UnscopedKey(), new TestSession()));

        // Assert
        Assert.Contains(AgentSessionStoreKey.AgentIdPartitionName, exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task GetSessionAsync_KeyWithoutAgentId_ThrowsAsync()
    {
        // Arrange
        var store = NewStore(new FakeStateStore());
        var agent = new TestAgent();

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(
            async () => await store.GetSessionAsync(agent, UnscopedKey()));

        // Assert
        Assert.Contains(AgentSessionStoreKey.AgentIdPartitionName, exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task DeleteSessionAsync_RemovesOnlyTheTargetedSessionAsync()
    {
        // Arrange
        var backing = new FakeStateStore();
        var store = NewStore(backing);
        var agent = new TestAgent(name: "Concierge");
        var aliceKey = Key("shared-conv", "user", "alice");
        var bobKey = Key("shared-conv", "user", "bob");
        await store.SaveSessionAsync(agent, aliceKey, new TestSession());
        await store.SaveSessionAsync(agent, bobKey, new TestSession());

        // Act
        await store.DeleteSessionAsync(agent, aliceKey);

        // Assert
        Assert.Null(await store.GetSessionAsync(agent, aliceKey));
        Assert.NotNull(await store.GetSessionAsync(agent, bobKey));
        var item = Assert.Single(backing.Items);
        Assert.Equal("\"a14:name:Concierge|s11:shared-conv|n4:user|v3:bob\"", item["key"].ToString());
    }

    [Fact]
    public async Task DeleteSessionAsync_NothingStored_DoesNotThrowAsync()
    {
        // Arrange
        var store = NewStore(new FakeStateStore());
        var agent = new TestAgent(name: "Concierge");

        // Act and assert
        await store.DeleteSessionAsync(agent, Key("conv-1"));
    }

    [Fact]
    public async Task DeleteSessionAsync_NothingStored_LogsTheIgnoredNotFoundAtDebugAsync()
    {
        // Arrange
        var logs = new RecordingLoggerFactory();
        var store = NewStore(new FakeStateStore(), logs);
        var agent = new TestAgent(name: "Concierge");

        // Act
        await store.DeleteSessionAsync(agent, Key("conv-1"));

        // Assert
        var entry = Assert.Single(logs.Entries);
        Assert.Equal(LogLevel.Debug, entry.Level);
        Assert.Equal(0, entry.EventId.Id);
        Assert.Equal("LogSessionNotFound", entry.EventId.Name);
        Assert.Equal(
            "Session 'conv-1' was not found in the Foundry state store 'agent-framework/sessions'. Nothing to delete.",
            entry.Message);
        Assert.IsType<FoundryStorageNotFoundException>(entry.Exception);
        AssertProperty(entry.Properties, "SessionId", "conv-1");
        AssertProperty(entry.Properties, "StoreName", FoundryAgentSessionStore.DefaultStoreName);
        AssertProperty(
            entry.Properties,
            "{OriginalFormat}",
            "Session '{SessionId}' was not found in the Foundry state store '{StoreName}'. Nothing to delete.");
    }

    [Fact]
    public async Task DeleteSessionAsync_StoredSession_DoesNotLogAsync()
    {
        // Arrange
        var logs = new RecordingLoggerFactory();
        var store = NewStore(new FakeStateStore(), logs);
        var agent = new TestAgent(name: "Concierge");
        await store.SaveSessionAsync(agent, Key("conv-1"), new TestSession());

        // Act
        await store.DeleteSessionAsync(agent, Key("conv-1"));

        // Assert
        Assert.Empty(logs.Entries);
    }

    [Fact]
    public async Task GetStoreAsync_ResolvesTheStoreOnceAcrossManyCallsAsync()
    {
        // Arrange: binding the store costs a round trip, so it must not happen per request.
        var backing = new FakeStateStore();
        var bindCount = 0;
        var store = new FoundryAgentSessionStore(_ =>
        {
            Interlocked.Increment(ref bindCount);
            return Task.FromResult<FoundryStateStore>(backing);
        });
        var agent = new TestAgent(name: "Concierge");

        // Act
        await store.SaveSessionAsync(agent, Key("conv-1"), new TestSession());
        await store.GetSessionAsync(agent, Key("conv-1"));
        await store.GetSessionAsync(agent, Key("conv-2"));

        // Assert
        Assert.Equal(1, bindCount);
    }

    [Fact]
    public async Task GetStoreAsync_FailedBinding_IsRetriedOnTheNextCallAsync()
    {
        // Arrange: a transient failure while binding must not disable the store for the process.
        var backing = new FakeStateStore();
        var attempts = 0;
        var store = new FoundryAgentSessionStore(_ =>
        {
            attempts++;
            return attempts == 1
                ? Task.FromException<FoundryStateStore>(new FoundryStorageApiException(503, "transient"))
                : Task.FromResult<FoundryStateStore>(backing);
        });
        var agent = new TestAgent(name: "Concierge");

        // Act
        await Assert.ThrowsAsync<FoundryStorageApiException>(
            async () => await store.GetSessionAsync(agent, Key("conv-1")));
        var session = await store.GetSessionAsync(agent, Key("conv-1"));

        // Assert
        Assert.Null(session);
        Assert.Equal(2, attempts);
    }

    [Fact]
    public async Task GetStoreAsync_CanceledBinding_IsRetriedOnTheNextCallAsync()
    {
        // Arrange: the shared binding task itself was canceled, rather than one caller choosing to
        // stop waiting for an otherwise healthy shared task.
        var backing = new FakeStateStore();
        var attempts = 0;
        var store = new FoundryAgentSessionStore(_ =>
        {
            attempts++;
            return attempts == 1
                ? Task.FromCanceled<FoundryStateStore>(new CancellationToken(canceled: true))
                : Task.FromResult<FoundryStateStore>(backing);
        });
        var agent = new TestAgent(name: "Concierge");

        // Act
        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            async () => await store.GetSessionAsync(agent, Key("conv-1")));
        var session = await store.GetSessionAsync(agent, Key("conv-1"));

        // Assert
        Assert.Null(session);
        Assert.Equal(2, attempts);
    }

    [Fact]
    public async Task GetStoreAsync_BindingFaultedWithCancellation_IsRetriedOnTheNextCallAsync()
    {
        // Arrange: some async APIs fault with OperationCanceledException instead of returning a
        // canceled task. That completed shared failure must not remain cached.
        var backing = new FakeStateStore();
        var attempts = 0;
        var store = new FoundryAgentSessionStore(_ =>
        {
            attempts++;
            return attempts == 1
                ? Task.FromException<FoundryStateStore>(new OperationCanceledException())
                : Task.FromResult<FoundryStateStore>(backing);
        });
        var agent = new TestAgent(name: "Concierge");

        // Act
        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            async () => await store.GetSessionAsync(agent, Key("conv-1")));
        var session = await store.GetSessionAsync(agent, Key("conv-1"));

        // Assert
        Assert.Null(session);
        Assert.Equal(2, attempts);
    }

    [Fact]
    public async Task GetStoreAsync_CallerCancellation_DoesNotDiscardTheSharedBindingAsync()
    {
        // Arrange
        var backing = new FakeStateStore();
        var binding = new TaskCompletionSource<FoundryStateStore>(TaskCreationOptions.RunContinuationsAsynchronously);
        var attempts = 0;
        var store = new FoundryAgentSessionStore(_ =>
        {
            attempts++;
            return binding.Task;
        });
        var agent = new TestAgent(name: "Concierge");
        using var cancellation = new CancellationTokenSource();
        cancellation.Cancel();

        // Act
        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            async () => await store.GetSessionAsync(agent, Key("conv-1"), cancellation.Token));
        binding.SetResult(backing);
        var session = await store.GetSessionAsync(agent, Key("conv-1"));

        // Assert
        Assert.Null(session);
        Assert.Equal(1, attempts);
    }

    [Theory]
    [InlineData("name:Concierge", "conv-1", "a14:name:Concierge|s6:conv-1")]
    [InlineData("default", "conv-1", "a7:default|s6:conv-1")]
    public void BuildLogicalKey_UsesLengthPrefixedComponents(
        string agentIdentity,
        string sessionId,
        string expected)
    {
        // Act
        string key = FoundryAgentSessionKeyEncoder.BuildLogicalKey(Key(sessionId, agentId: agentIdentity));

        // Assert
        Assert.Equal(expected, key);
    }

    [Fact]
    public void BuildLogicalKey_DelimitersInsideComponents_DoNotCollide()
    {
        // Act
        string first = FoundryAgentSessionKeyEncoder.BuildLogicalKey(Key("x:c-y", "user", "alice"));
        string second = FoundryAgentSessionKeyEncoder.BuildLogicalKey(Key("y", "user", "alice:c-x"));

        // Assert
        Assert.NotEqual(first, second);
        Assert.NotEqual(
            FoundryAgentSessionKeyEncoder.BuildStorageKey(first),
            FoundryAgentSessionKeyEncoder.BuildStorageKey(second));
    }

    [Fact]
    public void BuildItemKey_StaysWithinThePlatformKeyLimitForAnyInput()
    {
        // Arrange
        var logicalKey = FoundryAgentSessionKeyEncoder.BuildLogicalKey(
            Key(new string('s', 200), "user", new string('u', 200), $"name:{new string('a', 200)}"));

        // Act
        var itemKey = FoundryAgentSessionKeyEncoder.BuildStorageKey(logicalKey);

        // Assert
        Assert.InRange(itemKey.Length, 1, 128);
    }

    [Fact]
    public void BuildItemKey_IsStableAndDistinctPerLogicalKey()
    {
        // Arrange / Act
        var first = FoundryAgentSessionKeyEncoder.BuildStorageKey("a14:name:Concierge|s6:conv-1|n4:user|v5:alice");
        var same = FoundryAgentSessionKeyEncoder.BuildStorageKey("a14:name:Concierge|s6:conv-1|n4:user|v5:alice");
        var other = FoundryAgentSessionKeyEncoder.BuildStorageKey("a14:name:Concierge|s6:conv-1|n4:user|v3:bob");

        // Assert
        Assert.Equal(first, same);
        Assert.NotEqual(first, other);
    }

    [Fact]
    public void BuildItemKey_UnicodeIdentityAndSessionId_PreservePersistedKeyFormat()
    {
        // Arrange
        string logicalKey = FoundryAgentSessionKeyEncoder.BuildLogicalKey(Key("café-14", agentId: "agent-\U0001F9EA"));

        // Act
        string itemKey = FoundryAgentSessionKeyEncoder.BuildStorageKey(logicalKey);

        // Assert
        Assert.Equal("s-tmIDWsqj08Al9C8AxGGuML_-vdfC5nYlvcKeCcgxPHQ", itemKey);
    }

    [Fact]
    public void BuildItemKey_IncompleteUnicodeCharacter_IsRejected()
    {
        // Arrange
        string logicalKey = FoundryAgentSessionKeyEncoder.BuildLogicalKey(Key("session-\uD83D", agentId: "default"));

        // Act and assert
        Assert.Throws<ArgumentException>("logicalKey", () => FoundryAgentSessionKeyEncoder.BuildStorageKey(logicalKey));
    }

    [Fact]
    public void Constructor_NullOrWhitespaceStoreName_Throws()
    {
        // Act / Assert
        Assert.Throws<ArgumentNullException>(() => new FoundryAgentSessionStore(storeName: null!));
        Assert.Throws<ArgumentException>(() => new FoundryAgentSessionStore(storeName: "   "));
    }

    [Fact]
    public void Constructor_WithoutCredential_IsAllowedForTheSdkLocalFallback()
    {
        // Act
        var store = new FoundryAgentSessionStore();

        // Assert
        Assert.Equal(FoundryAgentSessionStore.DefaultStoreName, store.StoreName);
    }

    private static FoundryAgentSessionStore NewStore(FakeStateStore backing, ILoggerFactory? loggerFactory = null)
        => new(_ => Task.FromResult<FoundryStateStore>(backing), loggerFactory: loggerFactory);

    private static void AssertProperty(
        IReadOnlyList<KeyValuePair<string, object?>> properties,
        string name,
        object expectedValue)
    {
        var property = Assert.Single(properties, property => property.Key == name);
        Assert.Equal(expectedValue, property.Value);
    }

    private static AgentSessionStoreKey Key(
        string sessionId,
        string? partitionName = null,
        string? partitionValue = null,
        string agentId = "name:Concierge")
    {
        var key = new AgentSessionStoreKey(sessionId).WithPartition(AgentSessionStoreKey.AgentIdPartitionName, agentId);
        return partitionName is null ? key : key.WithPartition(partitionName, partitionValue!);
    }

    private static AgentSessionStoreKey LegacyKey(AgentSessionStoreKey key, string agentId)
        => key.WithPartition(AgentSessionStoreKey.AgentIdPartitionName, agentId);

    private static AgentSessionStoreKey UnscopedKey()
        => new AgentSessionStoreKey("conv-1").WithPartition("user", "alice");

    /// <summary>
    /// An in-memory stand-in for the platform state store. <see cref="FoundryStateStore"/> exposes a
    /// protected constructor and virtual members precisely so it can be substituted like this.
    /// </summary>
    private sealed class FakeStateStore : FoundryStateStore
    {
        private readonly ConcurrentDictionary<string, IDictionary<string, BinaryData>> _items = new(StringComparer.Ordinal);

        public Action<string>? AfterDelete { get; init; }

        public IReadOnlyCollection<IDictionary<string, BinaryData>> Items => (IReadOnlyCollection<IDictionary<string, BinaryData>>)this._items.Values;

        public override string Name => FoundryAgentSessionStore.DefaultStoreName;

        public override Task<StateStoreItemRef> SetItemAsync(
            string key,
            IDictionary<string, BinaryData> value,
            IReadOnlyDictionary<string, string>? tags = null,
            ETag ifMatch = default,
            bool requireExists = false,
            CancellationToken cancellationToken = default)
        {
            this._items[key] = value;
            return Task.FromResult(AzureAIAgentServerCoreStorageModelFactory.StateStoreItemRef(id: key, key: key, etag: new ETag("etag")));
        }

        public override Task<StateStoreItem?> GetItemAsync(string key, CancellationToken cancellationToken = default)
            => Task.FromResult(this._items.TryGetValue(key, out var value)
                ? AzureAIAgentServerCoreStorageModelFactory.StateStoreItem(id: key, key: key, value: value, etag: new ETag("etag"))
                : null);

        public override Task<DeletedStateStoreItem> DeleteItemAsync(string key, ETag ifMatch = default, CancellationToken cancellationToken = default)
        {
            cancellationToken.ThrowIfCancellationRequested();

            if (!this._items.TryRemove(key, out _))
            {
                throw new FoundryStorageNotFoundException("not found");
            }

            this.AfterDelete?.Invoke(key);
            return Task.FromResult(AzureAIAgentServerCoreStorageModelFactory.DeletedStateStoreItem(id: key, deleted: true));
        }
    }

    private sealed class TestSession : AgentSession
    {
    }

    private sealed class TestAgent : AIAgent
    {
        private readonly string _serializedJson;
        private readonly string? _name;

        public TestAgent(string serializedJson = "{}", string? name = null)
        {
            this._serializedJson = serializedJson;
            this._name = name;
        }

        public override string? Name => this._name;

        public int CreateCalls { get; private set; }
        public int SerializeCalls { get; private set; }
        public int DeserializeCalls { get; private set; }
        public JsonElement? LastDeserialized { get; private set; }

        protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default)
        {
            this.CreateCalls++;
            return new ValueTask<AgentSession>(new TestSession());
        }

        protected override ValueTask<JsonElement> SerializeSessionCoreAsync(AgentSession session, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
        {
            this.SerializeCalls++;
            using var doc = JsonDocument.Parse(this._serializedJson);
            return new ValueTask<JsonElement>(doc.RootElement.Clone());
        }

        protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(JsonElement serializedState, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
        {
            this.DeserializeCalls++;
            this.LastDeserialized = serializedState.Clone();
            return new ValueTask<AgentSession>(new TestSession());
        }

        protected override Task<AgentResponse> RunCoreAsync(IEnumerable<Extensions.AI.ChatMessage> messages, AgentSession? session = null, AgentRunOptions? options = null, CancellationToken cancellationToken = default)
            => throw new NotSupportedException();

        protected override IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(IEnumerable<Extensions.AI.ChatMessage> messages, AgentSession? session = null, AgentRunOptions? options = null, CancellationToken cancellationToken = default)
            => throw new NotSupportedException();
    }
}
