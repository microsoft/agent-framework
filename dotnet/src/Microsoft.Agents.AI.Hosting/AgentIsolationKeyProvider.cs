// Copyright (c) Microsoft. All rights reserved.

using System.Threading;
using System.Threading.Tasks;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Provides an abstract base class for resolving keys that isolate resources owned by hosted agents.
/// </summary>
/// <remarks>
/// <para>
/// The <c>Agent</c> prefix identifies the hosting API domain; it does not mean that agent instances
/// themselves are isolated. The returned key scopes agent-owned resources, such as sessions and A2A
/// tasks, to a logical partition (e.g., user ID, tenant ID, or composite key). Other agent resources,
/// such as memory or retrieval data, can use the same key when they require the same isolation boundary.
/// Derived classes implement the key resolution logic appropriate to their hosting environment.
/// </para>
/// <para>
/// Isolation does not authenticate callers or authorize access to agents and tools. Resolve keys from
/// trusted identity context and ensure they uniquely identify the intended user, tenant, or composite
/// boundary. Unvalidated request headers and continuation identifiers are not trusted identity.
/// HTTP hosts must separately authenticate callers and enforce endpoint authorization. Registering a
/// provider does not automatically partition application-owned memory, files, caches, or other stores.
/// </para>
/// <para>
/// When a key is unavailable or cannot be determined, implementations should return <see langword="null"/>.
/// Consuming stores can then enforce strict behavior (throwing an exception) or fall back to unscoped
/// storage based on their configuration.
/// </para>
/// </remarks>
public abstract class AgentIsolationKeyProvider
{
    /// <summary>
    /// Asynchronously retrieves the isolation key for agent-owned resources without request-specific context.
    /// </summary>
    /// <param name="cancellationToken">The <see cref="CancellationToken"/> to monitor for cancellation requests.</param>
    /// <returns>
    /// A task that represents the asynchronous operation. The task result contains the isolation key string,
    /// or <see langword="null"/> if no key is available.
    /// </returns>
    public ValueTask<string?> GetIsolationKeyAsync(CancellationToken cancellationToken = default)
        => this.GetIsolationKeyAsync(AgentIsolationContext.Empty, cancellationToken);

    /// <summary>
    /// Asynchronously retrieves the isolation key for agent-owned resources for the specified isolation context.
    /// </summary>
    /// <param name="context">
    /// The explicit caller and request context supplied by the hosting pipeline, or <see cref="AgentIsolationContext.Empty"/>
    /// when invoked outside a transport request.
    /// </param>
    /// <param name="cancellationToken">The <see cref="CancellationToken"/> to monitor for cancellation requests.</param>
    /// <returns>
    /// A task that represents the asynchronous operation. The task result contains the isolation key string,
    /// or <see langword="null"/> if no key is available in the supplied context.
    /// </returns>
    /// <remarks>
    /// Implementations should derive keys from trusted identity in <paramref name="context"/> (for example,
    /// <see cref="AgentIsolationContext.User"/>, <see cref="AgentIsolationContext.Services"/>, or
    /// <see cref="AgentIsolationContext.GetService{TService}"/>) or from host-level configuration for non-HTTP hosts.
    /// If the key cannot be determined, return <see langword="null"/> to allow consuming stores to enforce strict
    /// or pass-through behavior.
    /// </remarks>
    public abstract ValueTask<string?> GetIsolationKeyAsync(
        AgentIsolationContext context,
        CancellationToken cancellationToken = default);
}
