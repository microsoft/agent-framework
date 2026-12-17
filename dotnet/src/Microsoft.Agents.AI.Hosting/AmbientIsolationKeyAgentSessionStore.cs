// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Runtime.CompilerServices;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Shared.Diagnostics;

#pragma warning disable MAAI001 // Session storage types are experimental.

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// A delegating <see cref="AgentSessionStore"/> registered by <see cref="AgentHostBuilderExtensions"/> that applies
/// the agent's <see cref="AgentSessionIsolationOptions"/> when consumers resolve <see cref="AgentSessionStore"/>
/// directly from dependency injection.
/// </summary>
/// <remarks>
/// <para>
/// Unlike <see cref="IsolationKeyScopedAgentSessionStore"/>, which pins a single caller key for an entire hosting run,
/// this wrapper resolves the caller's key from <see cref="IsolationKeyProvider"/> on each store call so direct
/// dependency injection consumers (such as application-owned endpoints) honor <c>configureIsolation</c> automatically.
/// </para>
/// <para>
/// <see cref="IsolationKeyProvider"/> is resolved lazily on the first direct store call rather than during
/// construction so hosting endpoints that support scoped providers (such as AG-UI) can unwrap this decorator and
/// resolve the provider from the request scope without triggering captive-dependency failures on singleton stores.
/// </para>
/// </remarks>
internal class AmbientIsolationKeyAgentSessionStore : DelegatingAgentSessionStore
{
    private static readonly AsyncLocal<SuppressionFrame?> s_suppressedStores = new();

    private readonly IServiceProvider _serviceProvider;
    private readonly AmbientIsolationServiceMetadata? _metadata;
    private readonly HashSet<AmbientIsolationKeyAgentSessionStore>? _nestedAmbientStores;
    private readonly object _providerLock = new();
    private IsolationKeyProvider? _keyProvider;
    private bool _keyProviderResolved;

    private protected AmbientIsolationKeyAgentSessionStore(
        AgentSessionStore innerStore,
        IServiceProvider serviceProvider,
        AmbientIsolationServiceMetadata? metadata,
        bool allowMissingIsolationKey,
        HashSet<AmbientIsolationKeyAgentSessionStore>? nestedAmbientStores)
        : base(innerStore)
    {
        this._serviceProvider = Throw.IfNull(serviceProvider);
        this._metadata = metadata;
        this.AllowMissingIsolationKey = allowMissingIsolationKey;
        this._nestedAmbientStores = nestedAmbientStores;
    }

    /// <summary>
    /// Creates an ambient isolation wrapper that mirrors the disposal interfaces of <paramref name="innerStore"/>
    /// only when this wrapper owns disposal, avoiding DI tracking overhead for non-disposable transient stores.
    /// </summary>
    internal static AmbientIsolationKeyAgentSessionStore Create(
        AgentSessionStore innerStore,
        IServiceProvider serviceProvider,
        AmbientIsolationServiceMetadata? metadata,
        bool allowMissingIsolationKey,
        bool ownsInnerStore)
    {
        HashSet<AmbientIsolationKeyAgentSessionStore>? nestedAmbientStores = CollectNestedAmbientStores(innerStore);

        if (ownsInnerStore)
        {
            bool isDisposable = innerStore is IDisposable;
            bool isAsyncDisposable = innerStore is IAsyncDisposable;

            if (isDisposable && isAsyncDisposable)
            {
                return new DualDisposableWrapper(innerStore, serviceProvider, metadata, allowMissingIsolationKey, nestedAmbientStores);
            }

            if (isAsyncDisposable)
            {
                return new AsyncDisposableWrapper(innerStore, serviceProvider, metadata, allowMissingIsolationKey, nestedAmbientStores);
            }

            if (isDisposable)
            {
                return new DisposableWrapper(innerStore, serviceProvider, metadata, allowMissingIsolationKey, nestedAmbientStores);
            }
        }

        return new AmbientIsolationKeyAgentSessionStore(innerStore, serviceProvider, metadata, allowMissingIsolationKey, nestedAmbientStores);
    }

    /// <summary>
    /// Gets a value indicating whether missing isolation keys are allowed for this store.
    /// </summary>
    internal bool AllowMissingIsolationKey { get; }

    /// <summary>
    /// Returns the underlying store without this ambient isolation decorator so hosting endpoints can pin a
    /// request's isolation key once per run instead of re-querying the provider on each store call.
    /// </summary>
    internal AgentSessionStore Unwrap() => this.InnerStore;

    /// <summary>
    /// Finds any <see cref="AmbientIsolationKeyAgentSessionStore"/> instances reachable through
    /// <see cref="AgentSessionStore.GetService{TService}(object?)"/> inside <paramref name="store"/>.
    /// </summary>
    internal static HashSet<AmbientIsolationKeyAgentSessionStore>? CollectNestedAmbientStores(AgentSessionStore store)
    {
        HashSet<AmbientIsolationKeyAgentSessionStore>? nested = null;
        AgentSessionStore? current = store;
        while (current is DelegatingAgentSessionStore)
        {
            AmbientIsolationKeyAgentSessionStore? found = current.GetService<AmbientIsolationKeyAgentSessionStore>();
            if (found is null)
            {
                break;
            }

            nested ??= new HashSet<AmbientIsolationKeyAgentSessionStore>(ReferenceComparer.Instance);
            if (!nested.Add(found))
            {
                break;
            }

            current = found.Unwrap();
        }

        return nested;
    }

    /// <summary>
    /// Suppresses ambient isolation enforcement for the exact <paramref name="stores"/> instances during the
    /// current asynchronous call frame so an outer isolation authority's decision governs nested decorators.
    /// </summary>
    internal static SuppressionScope SuppressFor(HashSet<AmbientIsolationKeyAgentSessionStore>? stores)
    {
        if (stores is null)
        {
            return default;
        }

        SuppressionFrame? previous = s_suppressedStores.Value;
        s_suppressedStores.Value = new SuppressionFrame(stores, previous);
        return new SuppressionScope(previous, active: true);
    }

    /// <inheritdoc />
    public override async ValueTask<AgentSession?> GetSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(agent);
        _ = Throw.IfNull(key);

        if (IsSuppressed(this))
        {
            return await this.InnerStore.GetSessionAsync(agent, key, cancellationToken).ConfigureAwait(false);
        }

        AgentSessionStoreKey scopedKey = await this.ScopeAsync(key, cancellationToken).ConfigureAwait(false);
        using (SuppressFor(this._nestedAmbientStores))
        {
            return await this.InnerStore.GetSessionAsync(agent, scopedKey, cancellationToken).ConfigureAwait(false);
        }
    }

    /// <inheritdoc />
    public override async ValueTask<AgentSession> GetOrCreateSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(agent);
        _ = Throw.IfNull(key);

        if (IsSuppressed(this))
        {
            return await this.InnerStore.GetOrCreateSessionAsync(agent, key, cancellationToken).ConfigureAwait(false);
        }

        AgentSessionStoreKey scopedKey = await this.ScopeAsync(key, cancellationToken).ConfigureAwait(false);
        using (SuppressFor(this._nestedAmbientStores))
        {
            return await this.InnerStore.GetOrCreateSessionAsync(agent, scopedKey, cancellationToken).ConfigureAwait(false);
        }
    }

    /// <inheritdoc />
    public override async ValueTask SaveSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        AgentSession session,
        CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(agent);
        _ = Throw.IfNull(key);
        _ = Throw.IfNull(session);

        if (IsSuppressed(this))
        {
            await this.InnerStore.SaveSessionAsync(agent, key, session, cancellationToken).ConfigureAwait(false);
            return;
        }

        AgentSessionStoreKey scopedKey = await this.ScopeAsync(key, cancellationToken).ConfigureAwait(false);
        using (SuppressFor(this._nestedAmbientStores))
        {
            await this.InnerStore.SaveSessionAsync(agent, scopedKey, session, cancellationToken).ConfigureAwait(false);
        }
    }

    /// <inheritdoc />
    public override async ValueTask DeleteSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(agent);
        _ = Throw.IfNull(key);

        if (IsSuppressed(this))
        {
            await this.InnerStore.DeleteSessionAsync(agent, key, cancellationToken).ConfigureAwait(false);
            return;
        }

        AgentSessionStoreKey scopedKey = await this.ScopeAsync(key, cancellationToken).ConfigureAwait(false);
        using (SuppressFor(this._nestedAmbientStores))
        {
            await this.InnerStore.DeleteSessionAsync(agent, scopedKey, cancellationToken).ConfigureAwait(false);
        }
    }

    private static bool IsSuppressed(AmbientIsolationKeyAgentSessionStore store)
    {
        for (SuppressionFrame? frame = s_suppressedStores.Value; frame is not null; frame = frame.Previous)
        {
            if (frame.Stores.Contains(store))
            {
                return true;
            }
        }

        return false;
    }

    private IsolationKeyProvider? GetKeyProvider()
    {
        ServiceLifetime? providerLifetime = this._metadata?.GetIsolationKeyProviderLifetime();
        bool isRootProvider = this._metadata is not null && ReferenceEquals(this._serviceProvider, this._metadata.RootProvider);

        // Fail closed in both Development (ValidateScopes = true) and Production (ValidateScopes = false)
        // when a root-resolved store would otherwise capture a scoped IsolationKeyProvider across callers.
        if (providerLifetime == ServiceLifetime.Scoped && isRootProvider)
        {
            throw new InvalidOperationException(
                "A singleton or root-resolved AgentSessionStore cannot use a scoped IsolationKeyProvider directly. " +
                "Register IsolationKeyProvider as a singleton (for example with UseClaimsBasedAgentIsolation), " +
                "register the session store with ServiceLifetime.Scoped, or resolve the store through a hosting endpoint.");
        }

        // Never cache transient providers: a transient provider may snapshot caller identity at construction time.
        if (providerLifetime == ServiceLifetime.Transient)
        {
            return this._serviceProvider.GetService<IsolationKeyProvider>();
        }

        if (Volatile.Read(ref this._keyProviderResolved))
        {
            return this._keyProvider;
        }

        // Safe to resolve once for singleton/unregistered providers or a scoped provider within its own scope.
        lock (this._providerLock)
        {
            if (!this._keyProviderResolved)
            {
                this._keyProvider = this._serviceProvider.GetService<IsolationKeyProvider>();
                Volatile.Write(ref this._keyProviderResolved, true);
            }

            return this._keyProvider;
        }
    }

    private async ValueTask<AgentSessionStoreKey> ScopeAsync(
        AgentSessionStoreKey key,
        CancellationToken cancellationToken)
    {
        IsolationKeyProvider? keyProvider = this.GetKeyProvider();
        string? isolationKey = keyProvider is null
            ? null
            : await keyProvider.GetIsolationKeyAsync(cancellationToken).ConfigureAwait(false);

        if (!string.IsNullOrWhiteSpace(isolationKey))
        {
            return key.WithPartition(IsolationKeyScopedAgentSessionStore.IsolationPartitionName, isolationKey!);
        }

        if (!this.AllowMissingIsolationKey)
        {
            throw IsolationKeyScopedAgentSessionStoreFactory.CreateMissingIsolationKeyException();
        }

        // Fail closed when a caller without an isolation key supplies a key carrying the reserved isolation
        // partition (for example an anonymous spoof attempt or an older protocol package wrapping this store).
        if (key.Partitions?.ContainsKey(IsolationKeyScopedAgentSessionStore.IsolationPartitionName) == true)
        {
            throw new InvalidOperationException(
                $"The '{IsolationKeyScopedAgentSessionStore.IsolationPartitionName}' session key partition is managed by " +
                "the hosting isolation layer and cannot be supplied when no isolation key is available for the current caller.");
        }

        return key;
    }

    internal readonly struct SuppressionScope : IDisposable
    {
        private readonly SuppressionFrame? _previous;
        private readonly bool _active;

        public SuppressionScope(SuppressionFrame? previous, bool active)
        {
            this._previous = previous;
            this._active = active;
        }

        public void Dispose()
        {
            if (this._active)
            {
                s_suppressedStores.Value = this._previous;
            }
        }
    }

    internal sealed class SuppressionFrame(
        HashSet<AmbientIsolationKeyAgentSessionStore> stores,
        SuppressionFrame? previous)
    {
        public HashSet<AmbientIsolationKeyAgentSessionStore> Stores { get; } = stores;

        public SuppressionFrame? Previous { get; } = previous;
    }

    private sealed class ReferenceComparer : IEqualityComparer<AmbientIsolationKeyAgentSessionStore>
    {
        public static ReferenceComparer Instance { get; } = new();

        public bool Equals(AmbientIsolationKeyAgentSessionStore? x, AmbientIsolationKeyAgentSessionStore? y)
            => ReferenceEquals(x, y);

        public int GetHashCode(AmbientIsolationKeyAgentSessionStore obj)
            => RuntimeHelpers.GetHashCode(obj);
    }

    private sealed class DisposableWrapper(
        AgentSessionStore innerStore,
        IServiceProvider serviceProvider,
        AmbientIsolationServiceMetadata? metadata,
        bool allowMissingIsolationKey,
        HashSet<AmbientIsolationKeyAgentSessionStore>? nestedAmbientStores)
        : AmbientIsolationKeyAgentSessionStore(innerStore, serviceProvider, metadata, allowMissingIsolationKey, nestedAmbientStores), IDisposable
    {
        private int _disposed;

        public void Dispose()
        {
            if (Interlocked.Exchange(ref this._disposed, 1) == 0)
            {
                ((IDisposable)this.InnerStore).Dispose();
            }
        }
    }

    private sealed class AsyncDisposableWrapper(
        AgentSessionStore innerStore,
        IServiceProvider serviceProvider,
        AmbientIsolationServiceMetadata? metadata,
        bool allowMissingIsolationKey,
        HashSet<AmbientIsolationKeyAgentSessionStore>? nestedAmbientStores)
        : AmbientIsolationKeyAgentSessionStore(innerStore, serviceProvider, metadata, allowMissingIsolationKey, nestedAmbientStores), IAsyncDisposable
    {
        private int _disposed;

        public ValueTask DisposeAsync()
            => Interlocked.Exchange(ref this._disposed, 1) == 0
                ? ((IAsyncDisposable)this.InnerStore).DisposeAsync()
                : default;
    }

    private sealed class DualDisposableWrapper(
        AgentSessionStore innerStore,
        IServiceProvider serviceProvider,
        AmbientIsolationServiceMetadata? metadata,
        bool allowMissingIsolationKey,
        HashSet<AmbientIsolationKeyAgentSessionStore>? nestedAmbientStores)
        : AmbientIsolationKeyAgentSessionStore(innerStore, serviceProvider, metadata, allowMissingIsolationKey, nestedAmbientStores), IDisposable, IAsyncDisposable
    {
        private int _disposed;

        public void Dispose()
        {
            if (Interlocked.Exchange(ref this._disposed, 1) == 0)
            {
                ((IDisposable)this.InnerStore).Dispose();
            }
        }

        public ValueTask DisposeAsync()
            => Interlocked.Exchange(ref this._disposed, 1) == 0
                ? ((IAsyncDisposable)this.InnerStore).DisposeAsync()
                : default;
    }
}

/// <summary>
/// Tracks the root <see cref="IServiceProvider"/> and lazily resolves the registered <see cref="ServiceLifetime"/> of
/// <see cref="IsolationKeyProvider"/> so <see cref="AmbientIsolationKeyAgentSessionStore"/> can detect unsafe root
/// resolution of scoped providers even when scope validation is disabled.
/// </summary>
internal sealed class AmbientIsolationServiceMetadata(IServiceCollection services, IServiceProvider rootProvider)
{
    private readonly object _lock = new();
    private IServiceCollection? _services = services;
    private ServiceLifetime? _providerLifetime;
    private bool _providerLifetimeResolved;

    public IServiceProvider RootProvider { get; } = rootProvider;

    public ServiceLifetime? GetIsolationKeyProviderLifetime()
    {
        if (Volatile.Read(ref this._providerLifetimeResolved))
        {
            return this._providerLifetime;
        }

        lock (this._lock)
        {
            if (!this._providerLifetimeResolved)
            {
                ServiceLifetime? lifetime = null;
                if (this._services is not null)
                {
                    for (int i = this._services.Count - 1; i >= 0; i--)
                    {
                        ServiceDescriptor descriptor = this._services[i];
                        if (!descriptor.IsKeyedService && descriptor.ServiceType == typeof(IsolationKeyProvider))
                        {
                            lifetime = descriptor.Lifetime;
                            break;
                        }
                    }
                }

                this._providerLifetime = lifetime;
                this._services = null;
                Volatile.Write(ref this._providerLifetimeResolved, true);
            }

            return this._providerLifetime;
        }
    }
}

/// <summary>
/// A delegating <see cref="AgentSessionStore"/> that suppresses nested <see cref="AmbientIsolationKeyAgentSessionStore"/>
/// decorators when an outer registration or hosting run explicitly operates without ambient provider enforcement.
/// </summary>
internal class IsolationSuppressionAgentSessionStore : DelegatingAgentSessionStore
{
    private readonly HashSet<AmbientIsolationKeyAgentSessionStore> _nestedAmbientStores;

    private protected IsolationSuppressionAgentSessionStore(
        AgentSessionStore innerStore,
        HashSet<AmbientIsolationKeyAgentSessionStore> nestedAmbientStores)
        : base(innerStore)
    {
        this._nestedAmbientStores = nestedAmbientStores;
    }

    internal static IsolationSuppressionAgentSessionStore Create(
        AgentSessionStore innerStore,
        HashSet<AmbientIsolationKeyAgentSessionStore> nestedAmbientStores,
        bool ownsInnerStore)
    {
        if (ownsInnerStore)
        {
            bool isDisposable = innerStore is IDisposable;
            bool isAsyncDisposable = innerStore is IAsyncDisposable;

            if (isDisposable && isAsyncDisposable)
            {
                return new DualDisposableWrapper(innerStore, nestedAmbientStores);
            }

            if (isAsyncDisposable)
            {
                return new AsyncDisposableWrapper(innerStore, nestedAmbientStores);
            }

            if (isDisposable)
            {
                return new DisposableWrapper(innerStore, nestedAmbientStores);
            }
        }

        return new IsolationSuppressionAgentSessionStore(innerStore, nestedAmbientStores);
    }

    /// <inheritdoc />
    public override async ValueTask<AgentSession?> GetSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        using (AmbientIsolationKeyAgentSessionStore.SuppressFor(this._nestedAmbientStores))
        {
            return await this.InnerStore.GetSessionAsync(agent, key, cancellationToken).ConfigureAwait(false);
        }
    }

    /// <inheritdoc />
    public override async ValueTask<AgentSession> GetOrCreateSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        using (AmbientIsolationKeyAgentSessionStore.SuppressFor(this._nestedAmbientStores))
        {
            return await this.InnerStore.GetOrCreateSessionAsync(agent, key, cancellationToken).ConfigureAwait(false);
        }
    }

    /// <inheritdoc />
    public override async ValueTask SaveSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        AgentSession session,
        CancellationToken cancellationToken = default)
    {
        using (AmbientIsolationKeyAgentSessionStore.SuppressFor(this._nestedAmbientStores))
        {
            await this.InnerStore.SaveSessionAsync(agent, key, session, cancellationToken).ConfigureAwait(false);
        }
    }

    /// <inheritdoc />
    public override async ValueTask DeleteSessionAsync(
        AIAgent agent,
        AgentSessionStoreKey key,
        CancellationToken cancellationToken = default)
    {
        using (AmbientIsolationKeyAgentSessionStore.SuppressFor(this._nestedAmbientStores))
        {
            await this.InnerStore.DeleteSessionAsync(agent, key, cancellationToken).ConfigureAwait(false);
        }
    }

    private sealed class DisposableWrapper(
        AgentSessionStore innerStore,
        HashSet<AmbientIsolationKeyAgentSessionStore> nestedAmbientStores)
        : IsolationSuppressionAgentSessionStore(innerStore, nestedAmbientStores), IDisposable
    {
        private int _disposed;

        public void Dispose()
        {
            if (Interlocked.Exchange(ref this._disposed, 1) == 0)
            {
                ((IDisposable)this.InnerStore).Dispose();
            }
        }
    }

    private sealed class AsyncDisposableWrapper(
        AgentSessionStore innerStore,
        HashSet<AmbientIsolationKeyAgentSessionStore> nestedAmbientStores)
        : IsolationSuppressionAgentSessionStore(innerStore, nestedAmbientStores), IAsyncDisposable
    {
        private int _disposed;

        public ValueTask DisposeAsync()
            => Interlocked.Exchange(ref this._disposed, 1) == 0
                ? ((IAsyncDisposable)this.InnerStore).DisposeAsync()
                : default;
    }

    private sealed class DualDisposableWrapper(
        AgentSessionStore innerStore,
        HashSet<AmbientIsolationKeyAgentSessionStore> nestedAmbientStores)
        : IsolationSuppressionAgentSessionStore(innerStore, nestedAmbientStores), IDisposable, IAsyncDisposable
    {
        private int _disposed;

        public void Dispose()
        {
            if (Interlocked.Exchange(ref this._disposed, 1) == 0)
            {
                ((IDisposable)this.InnerStore).Dispose();
            }
        }

        public ValueTask DisposeAsync()
            => Interlocked.Exchange(ref this._disposed, 1) == 0
                ? ((IAsyncDisposable)this.InnerStore).DisposeAsync()
                : default;
    }
}
