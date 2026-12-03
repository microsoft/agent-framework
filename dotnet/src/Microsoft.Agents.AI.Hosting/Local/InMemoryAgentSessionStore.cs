// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Concurrent;
using System.Diagnostics.CodeAnalysis;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Provides an in-memory implementation of <see cref="AgentSessionStore"/> for development and testing scenarios.
/// </summary>
/// <remarks>
/// <para>
/// This implementation stores threads in memory using a concurrent dictionary and is suitable for:
/// <list type="bullet">
/// <item><description>Single-instance development scenarios</description></item>
/// <item><description>Testing and prototyping</description></item>
/// <item><description>Scenarios where session persistence across restarts is not required</description></item>
/// </list>
/// </para>
/// <para>
/// <strong>Warning:</strong> All stored threads will be lost when the application restarts.
/// For production use with multiple instances or persistence across restarts, use a durable storage implementation
/// such as Redis, SQL Server, or Azure Cosmos DB.
/// </para>
/// <para>
/// Sessions are identified only by the supplied <see cref="AgentSessionStoreKey"/>, including all of its partitions.
/// Callers that share one store between several agents must add the
/// <see cref="AgentSessionStoreKey.AgentIdPartitionName"/> partition. Hosting endpoints add it automatically.
/// </para>
/// <para>
/// <strong>Multi-user warning.</strong> Multi-user hosts must add a trusted caller partition to every key.
/// Hosting endpoints add the key from the registered <see cref="AgentIsolationKeyProvider"/> (typically
/// registered by calling <c>UseClaimsBasedAgentIsolation(...)</c> from <c>Microsoft.Agents.AI.Hosting.AspNetCore</c>).
/// Keys without such a partition are shared by every caller, which is only appropriate for single-user
/// applications and local development.
/// </para>
/// </remarks>
[Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
public sealed class InMemoryAgentSessionStore : AgentSessionStore
{
    private readonly ConcurrentDictionary<AgentSessionStoreKey, JsonElement> _sessions = new();

    /// <inheritdoc/>
    public override async ValueTask SaveSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        AgentSession session,
        CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(agent);
        _ = Throw.IfNull(key);
        _ = Throw.IfNull(session);

        this._sessions[key] = await agent.SerializeSessionAsync(session, cancellationToken: cancellationToken).ConfigureAwait(false);
    }

    /// <inheritdoc/>
    public override async ValueTask<AgentSession?> GetSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(agent);
        _ = Throw.IfNull(key);

        return this._sessions.TryGetValue(key, out JsonElement existingSession)
            ? await agent.DeserializeSessionAsync(existingSession, cancellationToken: cancellationToken).ConfigureAwait(false)
            : null;
    }

    /// <inheritdoc/>
    public override ValueTask DeleteSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(agent);
        _ = Throw.IfNull(key);

        this._sessions.TryRemove(key, out _);
        return default;
    }
}
