// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Diagnostics.CodeAnalysis;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// A delegating <see cref="AgentSessionStore"/> that adds an isolation partition from an
/// <see cref="AgentIsolationKeyProvider"/>.
/// </summary>
[Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
public sealed class IsolationKeyScopedAgentSessionStore : DelegatingAgentSessionStore
{
    private const string IsolationPartitionName = "isolation";

    private readonly AgentIsolationKeyProvider? _keyProvider;
    private readonly bool _strict;

    /// <summary>
    /// Initializes a new instance of the <see cref="IsolationKeyScopedAgentSessionStore"/> class.
    /// </summary>
    /// <param name="innerStore">The underlying <see cref="AgentSessionStore"/> to delegate to.</param>
    /// <param name="keyProvider">
    /// The <see cref="AgentIsolationKeyProvider"/> used to retrieve the isolation key when a bound key is not carried by <see cref="AIHostAgent"/>.
    /// </param>
    /// <param name="options">The options for configuring the session store. If null, defaults are used.</param>
    /// <exception cref="ArgumentNullException">
    /// <paramref name="innerStore"/> is <see langword="null"/>.
    /// </exception>
    public IsolationKeyScopedAgentSessionStore(
        AgentSessionStore innerStore,
        AgentIsolationKeyProvider? keyProvider,
        IsolationKeyScopedAgentSessionStoreOptions? options = null)
        : base(innerStore)
    {
        this._keyProvider = keyProvider;
        options ??= new IsolationKeyScopedAgentSessionStoreOptions();
        this._strict = options.Strict;
    }

    /// <inheritdoc />
    public override object? GetService(Type serviceType, object? serviceKey = null)
    {
        _ = Throw.IfNull(serviceType);

        if (serviceKey is null && serviceType.IsInstanceOfType(this))
        {
            return this;
        }

        if (serviceKey is null && this._keyProvider is not null && serviceType.IsInstanceOfType(this._keyProvider))
        {
            return this._keyProvider;
        }

        return this.InnerStore.GetService(serviceType, serviceKey);
    }

    /// <summary>
    /// Resolves the isolation key for the specified explicit <paramref name="context"/> without applying strict-mode enforcement yet.
    /// </summary>
    internal ValueTask<string?> ResolveIsolationKeyAsync(
        AgentIsolationContext context,
        CancellationToken cancellationToken)
    {
        _ = Throw.IfNull(context);

        if (this._keyProvider is null)
        {
            return new ValueTask<string?>((string?)null);
        }

        return NormalizeKeyAsync(this._keyProvider.GetIsolationKeyAsync(context, cancellationToken));

        static async ValueTask<string?> NormalizeKeyAsync(ValueTask<string?> task)
        {
            string? key = await task.ConfigureAwait(false);
            return string.IsNullOrWhiteSpace(key) ? null : key;
        }
    }

    /// <summary>
    /// Asynchronously retrieves the isolation key from the bound host agent or provider and validates it if in strict mode.
    /// </summary>
    /// <param name="agent">The agent whose session is being accessed.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>
    /// The isolation key string, or <see langword="null"/> if no key is available and non-strict mode is enabled.
    /// </returns>
    /// <exception cref="InvalidOperationException">
    /// No isolation key was available and strict mode is enabled.
    /// </exception>
    private async ValueTask<string?> GetIsolationKeyAsync(AIAgent agent, CancellationToken cancellationToken)
    {
        // Prefer an explicit key bound onto AIHostAgent (resolved from the originating request context)
        // so both foreground and detached background operations avoid ambient state and work even when
        // outer DelegatingAgentSessionStore decorators wrap this store.
        string? key;
        if (agent?.GetService<AIHostAgent>() is { HasBoundIsolationKey: true } hostAgent)
        {
            key = hostAgent.BoundIsolationKey;
        }
        else
        {
            key = this._keyProvider is not null
                ? await this._keyProvider.GetIsolationKeyAsync(AgentIsolationContext.Empty, cancellationToken).ConfigureAwait(false)
                : null;
        }

        if (string.IsNullOrWhiteSpace(key))
        {
            if (this._strict)
            {
                throw new InvalidOperationException("Agent isolation key is required but was not provided by the configured AgentIsolationKeyProvider.");
            }

            return null;
        }

        return key;
    }

    /// <summary>
    /// Adds the isolation value from the current hosting context to the session key.
    /// </summary>
    private async ValueTask<AgentSessionStoreKey> GetScopedKeyAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken)
    {
        _ = Throw.IfNull(key);

        string? isolationKey = await this.GetIsolationKeyAsync(agent, cancellationToken).ConfigureAwait(false);
        return isolationKey is null ? key : key.WithPartition(IsolationPartitionName, isolationKey);
    }

    /// <inheritdoc />
    public override async ValueTask<AgentSession?> GetSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        AgentSessionStoreKey scopedKey = await this.GetScopedKeyAsync(agent, key, cancellationToken).ConfigureAwait(false);
        return await this.InnerStore.GetSessionAsync(agent, scopedKey, cancellationToken).ConfigureAwait(false);
    }

    /// <inheritdoc />
    public override async ValueTask<AgentSession> GetOrCreateSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        AgentSessionStoreKey scopedKey = await this.GetScopedKeyAsync(agent, key, cancellationToken).ConfigureAwait(false);
        return await this.InnerStore.GetOrCreateSessionAsync(agent, scopedKey, cancellationToken).ConfigureAwait(false);
    }

    /// <inheritdoc />
    public override async ValueTask SaveSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        AgentSession session,
        CancellationToken cancellationToken = default)
    {
        AgentSessionStoreKey scopedKey = await this.GetScopedKeyAsync(agent, key, cancellationToken).ConfigureAwait(false);
        await this.InnerStore.SaveSessionAsync(agent, scopedKey, session, cancellationToken).ConfigureAwait(false);
    }

    /// <inheritdoc />
    public override async ValueTask DeleteSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        AgentSessionStoreKey scopedKey = await this.GetScopedKeyAsync(agent, key, cancellationToken).ConfigureAwait(false);
        await this.InnerStore.DeleteSessionAsync(agent, scopedKey, cancellationToken).ConfigureAwait(false);
    }
}
