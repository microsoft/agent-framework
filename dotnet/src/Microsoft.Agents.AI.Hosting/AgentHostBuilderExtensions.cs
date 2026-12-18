// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.DependencyInjection.Extensions;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Provides extension methods for configuring how an <see cref="AIAgent"/> is hosted.
/// </summary>
public static class AgentHostBuilderExtensions
{
    /// <summary>
    /// Configures the agent host builder to use an in-memory session store for agent session management.
    /// </summary>
    /// <param name="builder">The agent host builder to configure with the in-memory session store.</param>
    /// <param name="configureIsolation">An optional callback that changes the isolation settings of this agent's session store.
    /// By default, the caller's isolation key is added to every session key and is required.</param>
    /// <param name="lifetime">The dependency injection lifetime of the session store. Defaults to <see cref="ServiceLifetime.Singleton"/>.</param>
    /// <returns>The same <paramref name="builder"/> instance, configured to use an in-memory session store.</returns>
    /// <remarks>
    /// By default, the registered session store adds the key from <see cref="IsolationKeyProvider"/> to every session
    /// key and rejects operations without a key, both when resolved directly from dependency injection and when used
    /// through hosting endpoints. See <see cref="AgentSessionIsolationOptions"/>.
    /// This does not configure authentication or endpoint authorization.
    /// <para>
    /// Sessions are stored in each store instance. Use <see cref="ServiceLifetime.Singleton"/> to share sessions
    /// across requests. A scoped store does not share sessions across dependency injection scopes, and a transient
    /// store does not share sessions across resolutions.
    /// </para>
    /// </remarks>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public static IAgentHostBuilder WithInMemorySessionStore(this IAgentHostBuilder builder, Action<AgentSessionIsolationOptions>? configureIsolation = null, ServiceLifetime lifetime = ServiceLifetime.Singleton)
    {
        Throw.IfNull(builder);
        return builder.WithSessionStore(static (_, _) => new InMemoryAgentSessionStore(), configureIsolation, lifetime);
    }

    /// <summary>
    /// Registers the specified agent session store instance as a singleton.
    /// </summary>
    /// <param name="builder">The agent host builder to configure with the session store. Cannot be null.</param>
    /// <param name="store">The agent session store instance to register. Cannot be null.</param>
    /// <param name="configureIsolation">An optional callback that changes the isolation settings of this agent's session store.
    /// By default, the caller's isolation key is added to every session key and is required.</param>
    /// <returns>The same agent host builder instance, allowing for method chaining.</returns>
    /// <remarks>
    /// To use a different lifetime, use the <see cref="WithSessionStore(IAgentHostBuilder, Func{IServiceProvider, string, AgentSessionStore}, Action{AgentSessionIsolationOptions}, ServiceLifetime)"/>
    /// overload to create store instances as needed.
    /// By default, the registered session store adds the key from <see cref="IsolationKeyProvider"/> to every session
    /// key and rejects operations without a key, both when resolved directly from dependency injection and when used
    /// through hosting endpoints. See <see cref="AgentSessionIsolationOptions"/>.
    /// This does not configure authentication or endpoint authorization.
    /// </remarks>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public static IAgentHostBuilder WithSessionStore(this IAgentHostBuilder builder, AgentSessionStore store, Action<AgentSessionIsolationOptions>? configureIsolation = null)
    {
        Throw.IfNull(builder);
        Throw.IfNull(store);
        return builder.WithSessionStore((sp, key) => store, configureIsolation);
    }

    /// <summary>
    /// Configures the agent host builder to use a custom session store implementation for agent sessions.
    /// </summary>
    /// <param name="builder">The agent host builder to configure.</param>
    /// <param name="createAgentSessionStore">A factory function that creates an agent session store instance using the provided service provider and agent
    /// name.</param>
    /// <param name="configureIsolation">An optional callback that changes the isolation settings of this agent's session store.
    /// By default, the caller's isolation key is added to every session key and is required.</param>
    /// <param name="lifetime">The DI service lifetime for the session store registration. Defaults to <see cref="ServiceLifetime.Singleton"/>
    /// because session stores persist conversation state across requests and are consumed independently of the agent's lifetime.</param>
    /// <returns>The same agent host builder instance, enabling further configuration.</returns>
    /// <remarks>
    /// By default, the registered session store adds the key from <see cref="IsolationKeyProvider"/> to every session
    /// key and rejects operations without a key, including when no <see cref="IsolationKeyProvider"/> is registered.
    /// This applies both when resolving <see cref="AgentSessionStore"/> directly from dependency injection and when
    /// running through hosting endpoints. See <see cref="AgentSessionIsolationOptions"/>. Hosts must resolve identity
    /// from a trusted source and separately enforce authentication and authorization at their entry points.
    /// </remarks>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public static IAgentHostBuilder WithSessionStore(this IAgentHostBuilder builder, Func<IServiceProvider, string, AgentSessionStore> createAgentSessionStore, Action<AgentSessionIsolationOptions>? configureIsolation = null, ServiceLifetime lifetime = ServiceLifetime.Singleton)
    {
        Throw.IfNull(builder);
        Throw.IfNull(createAgentSessionStore);

        // Hosting endpoints and direct DI consumers both honor these settings.
        var isolationOptions = new AgentSessionIsolationOptions();
        configureIsolation?.Invoke(isolationOptions);
        builder.Services.AddKeyedSingleton(builder.Name, isolationOptions);
        builder.Services.TryAddSingleton(sp => new RootServiceProviderMarker(sp));

        builder.Services.AddKeyedService(builder.Name, (sp, key) =>
        {
            Throw.IfNull(key);
            var keyString = key as string;
            Throw.IfNullOrEmpty(keyString);

            AgentSessionStore store = createAgentSessionStore(sp, keyString) ??
                throw new InvalidOperationException($"The agent session store factory did not return a valid {nameof(AgentSessionStore)} instance for key '{keyString}'.");

            // Unwrap any outer ambient isolation decorator returned by a nested store resolution so this
            // registration's own isolationOptions control the effective policy. When unwrapped, the original
            // DI registration still owns disposal of the underlying store.
            bool unwrappedOuter = false;
            while (store is AmbientIsolationKeyAgentSessionStore existingWrapper)
            {
                unwrappedOuter = true;
                store = existingWrapper.Unwrap();
            }

            bool ownsInnerStore = !unwrappedOuter;

            if (isolationOptions.DisableIsolationKeyProvider)
            {
                HashSet<AmbientIsolationKeyAgentSessionStore>? nestedAmbientStores =
                    AmbientIsolationKeyAgentSessionStore.CollectNestedAmbientStores(store);
                if (nestedAmbientStores is not null)
                {
                    return IsolationSuppressionAgentSessionStore.Create(store, nestedAmbientStores, ownsInnerStore);
                }

                // Prevent DI from tracking and double-disposing (or prematurely disposing on a shorter scope)
                // a disposable store unwrapped from another agent's registration.
                return !ownsInnerStore && (store is IDisposable || store is IAsyncDisposable)
                    ? new NonOwningAgentSessionStore(store)
                    : store;
            }

            // Wrap the registered store so direct DI consumers (such as application-owned endpoints) enforce
            // configureIsolation automatically. Built-in hosting endpoints unwrap this decorator to pin the
            // caller's isolation key once per run.
            return AmbientIsolationKeyAgentSessionStore.Create(
                store,
                sp,
                sp.GetService<RootServiceProviderMarker>(),
                isolationOptions.AllowMissingIsolationKey,
                ownsInnerStore);
        }, lifetime);

        return builder;
    }
}
