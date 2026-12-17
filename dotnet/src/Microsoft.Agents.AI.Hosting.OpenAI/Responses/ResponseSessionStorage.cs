// Copyright (c) Microsoft. All rights reserved.

using System.Threading;
using System.Threading.Tasks;

#pragma warning disable MAAI001 // Session storage types are experimental.

namespace Microsoft.Agents.AI.Hosting.OpenAI.Responses;

/// <summary>
/// Loads and saves the persisted sessions of the agent selected for a response.
/// </summary>
/// <param name="store">
/// The agent's session store, already wrapped to add the caller's isolation key to each session key.
/// </param>
/// <param name="agentName">The agent's registration name, which identifies its persisted sessions.</param>
internal sealed class ResponseSessionStorage(AgentSessionStore store, string agentName)
{
    /// <summary>
    /// Gets the session stored under <paramref name="sessionId"/>, or creates a new one.
    /// </summary>
    public ValueTask<AgentSession> GetOrCreateSessionAsync(
        AIAgent agent,
        string sessionId,
        CancellationToken cancellationToken)
        => store.GetOrCreateSessionAsync(agent, this.CreateKey(sessionId), cancellationToken);

    /// <summary>
    /// Saves <paramref name="session"/> under <paramref name="sessionId"/>.
    /// </summary>
    public ValueTask SaveSessionAsync(
        AIAgent agent,
        string sessionId,
        AgentSession session,
        CancellationToken cancellationToken)
        => store.SaveSessionAsync(agent, this.CreateKey(sessionId), session, cancellationToken);

    private AgentSessionStoreKey CreateKey(string sessionId) =>
        new AgentSessionStoreKey(sessionId).WithPartition(AgentSessionStoreKey.AgentIdPartitionName, agentName);
}
