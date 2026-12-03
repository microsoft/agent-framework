// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Threading;
using System.Threading.Tasks;

#pragma warning disable MAAI001 // Session storage types are experimental.

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// A delegating <see cref="AgentSessionStore"/> that adds one caller's isolation key as the
/// <see cref="IsolationPartitionName"/> partition of every session key.
/// </summary>
/// <remarks>
/// Instances are created for a single run by <see cref="IsolationKeyScopedAgentSessionStoreFactory"/>, which gets the
/// caller's key once when the run starts. Hosting endpoints build keys with only the partitions they own, such as the
/// session identifier and the <see cref="AgentSessionStoreKey.AgentIdPartitionName"/> partition. The isolation
/// partition always replaces any existing value, so a caller can never choose its own isolation key.
/// </remarks>
internal sealed class IsolationKeyScopedAgentSessionStore : DelegatingAgentSessionStore
{
    /// <summary>
    /// The name of the partition that holds the caller's isolation key.
    /// </summary>
    internal const string IsolationPartitionName = "isolation";

    private readonly string _isolationKey;

    /// <summary>
    /// Initializes a new instance of the <see cref="IsolationKeyScopedAgentSessionStore"/> class.
    /// </summary>
    /// <param name="innerStore">The store that persists the sessions.</param>
    /// <param name="isolationKey">The caller's isolation key for the run.</param>
    public IsolationKeyScopedAgentSessionStore(AgentSessionStore innerStore, string isolationKey)
        : base(innerStore)
    {
        if (string.IsNullOrWhiteSpace(isolationKey))
        {
            throw new ArgumentException("The isolation key must not be null or whitespace.", nameof(isolationKey));
        }

        this._isolationKey = isolationKey;
    }

    /// <inheritdoc />
    public override ValueTask<AgentSession?> GetSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
        => this.InnerStore.GetSessionAsync(agent, this.Scope(key), cancellationToken);

    /// <inheritdoc />
    public override ValueTask<AgentSession> GetOrCreateSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
        => this.InnerStore.GetOrCreateSessionAsync(agent, this.Scope(key), cancellationToken);

    /// <inheritdoc />
    public override ValueTask SaveSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        AgentSession session,
        CancellationToken cancellationToken = default)
        => this.InnerStore.SaveSessionAsync(agent, this.Scope(key), session, cancellationToken);

    /// <inheritdoc />
    public override ValueTask DeleteSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
        => this.InnerStore.DeleteSessionAsync(agent, this.Scope(key), cancellationToken);

    private AgentSessionStoreKey Scope(AgentSessionStoreKey key)
    {
        if (key is null)
        {
            throw new ArgumentNullException(nameof(key));
        }

        return key.WithPartition(IsolationPartitionName, this._isolationKey);
    }
}
