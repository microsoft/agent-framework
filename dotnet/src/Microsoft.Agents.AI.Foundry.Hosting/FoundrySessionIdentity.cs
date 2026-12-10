// Copyright (c) Microsoft. All rights reserved.

using System;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Foundry.Hosting;

/// <summary>
/// Resolves the agent identity that the Foundry response handler puts in the
/// <see cref="AgentSessionStoreKey.AgentIdPartitionName"/> partition of every session key.
/// </summary>
internal static class FoundrySessionIdentity
{
    /// <summary>The prefix of the identity of an agent's sessions that is derived from its name.</summary>
    private const string NameIdentityPrefix = "name:";

    /// <summary>
    /// The prefix of the identity that releases through 1.28.0 gave the sessions of an agent resolved from a
    /// keyed registration that was not also the default agent. Nothing is saved under it any more.
    /// </summary>
    private const string LegacyKeyIdentityPrefix = "key:";

    /// <summary>
    /// Resolves the stable identity used to partition session storage for the agent a container serves.
    /// </summary>
    /// <remarks>
    /// The identity is <c>name:{agent.Name}</c> when the agent has a name, or <c>default</c> otherwise. It is
    /// the identity releases through 1.28.0 gave the default agent, so sessions saved by such a container are
    /// still found. Sessions those releases saved under a keyed registration are found through
    /// <see cref="GetLegacy(string)"/>. The name must stay the same across requests,
    /// including for an agent created per response run, because a different name is a different identity.
    /// </remarks>
    /// <param name="agent">The agent the container serves.</param>
    /// <returns>The stable session storage identity.</returns>
    internal static string Resolve(AIAgent agent)
    {
        _ = Throw.IfNull(agent);

        return !string.IsNullOrWhiteSpace(agent.Name)
            ? NameIdentityPrefix + agent.Name
            : "default";
    }

    /// <summary>
    /// Gets the identity under which releases through 1.28.0 may have saved the sessions of the agent that
    /// now uses <paramref name="sessionStorageIdentity"/>, so they can still be read.
    /// </summary>
    /// <remarks>
    /// <para>
    /// Those releases saved the sessions of an agent resolved from a keyed registration that was not also the
    /// default agent under <c>key:{registrationKey}</c>, for example the second agent a container registered
    /// with <c>AddFoundryResponses(agent)</c>. The only such sessions this can recover are those of an agent
    /// registered under its own name, so the legacy identity is derived from the current
    /// <c>name:{agent.Name}</c> identity and never from anything a request carries. Other identities,
    /// including <c>default</c> for an unnamed agent, have no legacy counterpart.
    /// </para>
    /// <para>
    /// Only the agent component of a storage key is replaced. The session id and every partition, including
    /// the user partition, are kept, so the legacy identity cannot reach another user's or another
    /// conversation's session.
    /// </para>
    /// </remarks>
    /// <param name="sessionStorageIdentity">The identity the agent's sessions are saved under now.</param>
    /// <returns>The legacy identity, or <see langword="null"/> when there is none.</returns>
    internal static string? GetLegacy(string sessionStorageIdentity)
    {
        _ = Throw.IfNull(sessionStorageIdentity);

        return sessionStorageIdentity.StartsWith(NameIdentityPrefix, StringComparison.Ordinal)
            ? string.Concat(LegacyKeyIdentityPrefix, sessionStorageIdentity.AsSpan(NameIdentityPrefix.Length))
            : null;
    }
}
