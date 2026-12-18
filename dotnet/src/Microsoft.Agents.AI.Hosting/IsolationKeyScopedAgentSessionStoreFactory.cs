// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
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
    private readonly bool _disabled;
    private readonly bool _keyRequired;
    private readonly bool _hasOptions;

    private IsolationKeyScopedAgentSessionStoreFactory(
        IsolationKeyProvider? keyProvider,
        bool disabled,
        bool keyRequired,
        bool hasOptions)
    {
        this._keyProvider = keyProvider;
        this._disabled = disabled;
        this._keyRequired = keyRequired;
        this._hasOptions = hasOptions;
    }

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
            return new IsolationKeyScopedAgentSessionStoreFactory(keyProvider: null, disabled: true, keyRequired: false, hasOptions: true);
        }

        IsolationKeyProvider? keyProvider = services.GetService<IsolationKeyProvider>();
        bool keyRequired = options is null ? keyProvider is not null : !options.AllowMissingIsolationKey;
        return new IsolationKeyScopedAgentSessionStoreFactory(keyProvider, disabled: false, keyRequired, hasOptions: options is not null);
    }

    /// <summary>
    /// Creates the store for a run, asking the <see cref="IsolationKeyProvider"/> for the caller's key once.
    /// </summary>
    /// <param name="store">The agent's session store.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The store to use for the run.</returns>
    /// <remarks>Call this while the caller's request is still active, so the provider can identify the caller.</remarks>
    public async ValueTask<AgentSessionStore> CreateStoreAsync(AgentSessionStore store, CancellationToken cancellationToken = default)
    {
        if (store is null)
        {
            throw new ArgumentNullException(nameof(store));
        }

        if (this._disabled)
        {
            return this.CreateStore(store, isolationKey: null);
        }

        string? isolationKey = this._keyProvider is null
            ? null
            : await this._keyProvider.GetIsolationKeyAsync(cancellationToken).ConfigureAwait(false);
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

        // Unwrap any DI-level ambient isolation decorator added by WithSessionStore before applying
        // per-run isolation. Otherwise hosting endpoints would re-query IsolationKeyProvider on every
        // store call, breaking background execution after the originating HTTP request has ended.
        bool unwrappedRequiresKey = false;
        while (store is AmbientIsolationKeyAgentSessionStore ambientStore)
        {
            unwrappedRequiresKey |= !ambientStore.AllowMissingIsolationKey;
            store = ambientStore.Unwrap();
        }

        HashSet<AmbientIsolationKeyAgentSessionStore>? nestedAmbientStores =
            AmbientIsolationKeyAgentSessionStore.CollectNestedAmbientStores(store);
        if (nestedAmbientStores is not null)
        {
            foreach (AmbientIsolationKeyAgentSessionStore nestedStore in nestedAmbientStores)
            {
                unwrappedRequiresKey |= !nestedStore.AllowMissingIsolationKey;
            }
        }

        if (this._disabled)
        {
            return nestedAmbientStores is null
                ? store
                : IsolationSuppressionAgentSessionStore.Create(store, nestedAmbientStores, ownsInnerStore: false);
        }

        if (!string.IsNullOrWhiteSpace(isolationKey))
        {
            return new IsolationKeyScopedAgentSessionStore(store, isolationKey!, nestedAmbientStores);
        }

        // Preserve strict isolation when an agent without its own AgentSessionIsolationOptions shares a store
        // originally registered via WithSessionStore with AllowMissingIsolationKey = false.
        if (this._keyRequired || (!this._hasOptions && unwrappedRequiresKey))
        {
            throw CreateMissingIsolationKeyException();
        }

        return nestedAmbientStores is null
            ? store
            : IsolationSuppressionAgentSessionStore.Create(store, nestedAmbientStores, ownsInnerStore: false);
    }

    internal static InvalidOperationException CreateMissingIsolationKeyException()
        => new(
            "An agent isolation key is required for this agent's sessions, but none was available. " +
            "Register an IsolationKeyProvider (for example with UseClaimsBasedAgentIsolation) that returns a key " +
            "for every caller, or set AgentSessionIsolationOptions.AllowMissingIsolationKey for the agent's session store.");
}
