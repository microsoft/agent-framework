// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.DependencyInjection;

#pragma warning disable MAAI001 // Session storage types are experimental.

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Creates, for each run, a session store that isolates an agent's sessions per caller.
/// </summary>
/// <remarks>
/// <para>
/// A factory is created once per agent and holds the agent's <see cref="AgentSessionIsolationOptions"/> and the
/// registered <see cref="IsolationKeyProvider"/>. At the start of each run, the host asks the factory for a store.
/// The factory gets the caller's isolation key once and returns an <see cref="IsolationKeyScopedAgentSessionStore"/>
/// that uses that key for the whole run.
/// </para>
/// <para>
/// When no key is available, the key is required, and creating the store throws, unless
/// <see cref="AgentSessionIsolationOptions.AllowMissingIsolationKey"/> is set for the agent. Agents without registered
/// isolation settings require a key only when an <see cref="IsolationKeyProvider"/> is registered.
/// </para>
/// </remarks>
internal sealed class IsolationKeyScopedAgentSessionStoreFactory
{
    private readonly IsolationKeyProvider? _keyProvider;
    private readonly Func<IsolationKeyContext, CancellationToken, ValueTask<string?>>? _resolveKeyAsync;
    private readonly bool _keyRequired;

    private IsolationKeyScopedAgentSessionStoreFactory(
        IsolationKeyProvider? keyProvider,
        Func<IsolationKeyContext, CancellationToken, ValueTask<string?>>? resolveKeyAsync,
        bool disabled,
        bool keyRequired)
    {
        this._keyProvider = keyProvider;
        this._resolveKeyAsync = resolveKeyAsync;
        this.IsDisabled = disabled;
        this._keyRequired = keyRequired;
    }

    internal bool IsDisabled { get; }

    /// <summary>
    /// Creates a factory for an agent, using the isolation settings registered for it.
    /// </summary>
    /// <param name="services">The service provider used to resolve the isolation settings and key provider.</param>
    /// <param name="agentName">
    /// The name of the agent's hosting registration, used to find its <see cref="AgentSessionIsolationOptions"/>,
    /// or <see langword="null"/> when the agent is not registered by name.
    /// </param>
    /// <returns>The factory.</returns>
    public static IsolationKeyScopedAgentSessionStoreFactory Create(IServiceProvider services, string? agentName)
    {
        if (services is null)
        {
            throw new ArgumentNullException(nameof(services));
        }

        AgentSessionIsolationOptions? options = agentName is null
            ? null
            : services.GetKeyedService<AgentSessionIsolationOptions>(agentName);
        if (options is { DisableIsolationKeyProvider: true })
        {
            return new IsolationKeyScopedAgentSessionStoreFactory(keyProvider: null, resolveKeyAsync: null, disabled: true, keyRequired: false);
        }

        IsolationKeyProvider? keyProvider = services.GetService<IsolationKeyProvider>();
        bool keyRequired = options is null ? keyProvider is not null : !options.AllowMissingIsolationKey;
        return new IsolationKeyScopedAgentSessionStoreFactory(keyProvider, resolveKeyAsync: null, disabled: false, keyRequired);
    }

    /// <summary>
    /// Creates a factory for an agent without eagerly resolving <see cref="IsolationKeyProvider"/> from
    /// <paramref name="services"/>, so singleton hosts and detached background scopes do not trigger
    /// root-scope or out-of-request instantiation of scoped providers.
    /// </summary>
    public static IsolationKeyScopedAgentSessionStoreFactory CreateForDeferredProvider(
        IServiceProvider services,
        string? agentName,
        bool hasIsolationKeyProvider,
        Func<IsolationKeyContext, CancellationToken, ValueTask<string?>>? resolveKeyAsync = null)
    {
        if (services is null)
        {
            throw new ArgumentNullException(nameof(services));
        }

        AgentSessionIsolationOptions? options = agentName is null
            ? null
            : services.GetKeyedService<AgentSessionIsolationOptions>(agentName);
        if (options is { DisableIsolationKeyProvider: true })
        {
            return new IsolationKeyScopedAgentSessionStoreFactory(keyProvider: null, resolveKeyAsync: null, disabled: true, keyRequired: false);
        }

        bool keyRequired = options is null ? hasIsolationKeyProvider : !options.AllowMissingIsolationKey;
        return new IsolationKeyScopedAgentSessionStoreFactory(
            keyProvider: null,
            resolveKeyAsync: hasIsolationKeyProvider ? resolveKeyAsync : null,
            disabled: false,
            keyRequired);
    }

    /// <summary>
    /// Creates the store for a run without request-specific context, asking the <see cref="IsolationKeyProvider"/> for the caller's key once.
    /// </summary>
    /// <param name="store">The agent's session store.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The store to use for the run.</returns>
    public ValueTask<AgentSessionStore> CreateStoreAsync(AgentSessionStore store, CancellationToken cancellationToken = default)
        => this.CreateStoreAsync(store, IsolationKeyContext.Empty, cancellationToken);

    /// <summary>
    /// Creates the store for a run using the explicit <paramref name="context"/>, asking the <see cref="IsolationKeyProvider"/> for the caller's key once.
    /// </summary>
    /// <param name="store">The agent's session store.</param>
    /// <param name="context">The explicit caller and request context.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The store to use for the run.</returns>
    /// <remarks>Call this while the caller's request is still active, so the provider can identify the caller.</remarks>
    public async ValueTask<AgentSessionStore> CreateStoreAsync(
        AgentSessionStore store,
        IsolationKeyContext context,
        CancellationToken cancellationToken = default)
    {
        if (store is null)
        {
            throw new ArgumentNullException(nameof(store));
        }

        if (context is null)
        {
            throw new ArgumentNullException(nameof(context));
        }

        if (this.IsDisabled)
        {
            return store;
        }

        string? isolationKey = this._keyProvider is not null
            ? await this._keyProvider.GetIsolationKeyAsync(context, cancellationToken).ConfigureAwait(false)
            : this._resolveKeyAsync is not null
                ? await this._resolveKeyAsync(context, cancellationToken).ConfigureAwait(false)
                : null;
        return this.CreateStore(store, isolationKey);
    }

    /// <summary>
    /// Creates the store for a run, using a caller's key that the host already has.
    /// </summary>
    /// <param name="store">The agent's session store.</param>
    /// <param name="isolationKey">
    /// The caller's isolation key, read from the <see cref="IsolationKeyProvider"/> while the caller's request was
    /// active, or <see langword="null"/> when none was available.
    /// </param>
    /// <returns>The store to use for the run.</returns>
    /// <remarks>Use this when the run may continue after the caller's request has ended, for example in background execution.</remarks>
    public AgentSessionStore CreateStore(AgentSessionStore store, string? isolationKey)
    {
        if (store is null)
        {
            throw new ArgumentNullException(nameof(store));
        }

        if (this.IsDisabled)
        {
            return store;
        }

        if (!string.IsNullOrWhiteSpace(isolationKey))
        {
            return new IsolationKeyScopedAgentSessionStore(store, isolationKey!);
        }

        if (this._keyRequired)
        {
            throw new InvalidOperationException(
                "An agent isolation key is required for this agent's sessions, but none was available. " +
                "Register an IsolationKeyProvider (for example with UseClaimsBasedAgentIsolation) that returns a key " +
                "for every caller, or set AgentSessionIsolationOptions.AllowMissingIsolationKey for the agent's session store.");
        }

        return store;
    }
}
