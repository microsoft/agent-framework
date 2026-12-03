// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Threading.Tasks;
using Azure.Storage.Blobs;

namespace Microsoft.Agents.AI.Hosting.AzureStorage.UnitTests;

/// <summary>
/// Verifies session key checks that run before Azure Blob Storage is contacted.
/// </summary>
public sealed class AzureBlobAgentSessionStoreKeyTests
{
    private static readonly AgentSessionStoreKey s_keyWithoutAgentId =
        new AgentSessionStoreKey("session-1").WithPartition("user", "user-1");

    private readonly AIAgent _agent = new ChatClientAgent(new NotInvokedChatClient(), name: "assistant");

    // Points at storage that is never contacted, because the key is rejected first.
    private readonly AzureBlobAgentSessionStore _store = new(new BlobContainerClient("UseDevelopmentStorage=true", "agent-sessions"));

    [Fact]
    public async Task SaveSessionAsync_KeyWithoutAgentId_ThrowsAsync()
    {
        // Arrange
        AgentSession session = await this._agent.CreateSessionAsync();

        // Act & Assert
        await Assert.ThrowsAsync<InvalidOperationException>(
            () => this._store.SaveSessionAsync(this._agent, s_keyWithoutAgentId, session).AsTask());
    }

    [Fact]
    public async Task GetSessionAsync_KeyWithoutAgentId_ThrowsAsync()
    {
        // Act & Assert
        await Assert.ThrowsAsync<InvalidOperationException>(
            () => this._store.GetSessionAsync(this._agent, s_keyWithoutAgentId).AsTask());
    }

    [Fact]
    public async Task DeleteSessionAsync_KeyWithoutAgentId_ThrowsAsync()
    {
        // Act & Assert
        await Assert.ThrowsAsync<InvalidOperationException>(
            () => this._store.DeleteSessionAsync(this._agent, s_keyWithoutAgentId).AsTask());
    }
}
