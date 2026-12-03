// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Diagnostics.CodeAnalysis;
using Microsoft.Extensions.DependencyInjection;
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
    /// <returns>The same <paramref name="builder"/> instance, configured to use an in-memory session store.</returns>
    /// <remarks>
    /// By default, hosting endpoints add the key from <see cref="AgentIsolationKeyProvider"/> to every session key and
    /// reject requests without a key. See <see cref="AgentSessionIsolationOptions"/>.
    /// This does not configure authentication or endpoint authorization.
    /// </remarks>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public static IAgentHostBuilder WithInMemorySessionStore(this IAgentHostBuilder builder, Action<AgentSessionIsolationOptions>? configureIsolation = null)
        => builder.WithSessionStore(new InMemoryAgentSessionStore(), configureIsolation);

    /// <summary>
    /// Registers the specified agent session store with the agent host builder, enabling session-specific storage for
    /// agent operations.
    /// </summary>
    /// <param name="builder">The agent host builder to configure with the session store. Cannot be null.</param>
    /// <param name="store">The agent session store instance to register. Cannot be null.</param>
    /// <param name="configureIsolation">An optional callback that changes the isolation settings of this agent's session store.
    /// By default, the caller's isolation key is added to every session key and is required.</param>
    /// <returns>The same agent host builder instance, allowing for method chaining.</returns>
    /// <remarks>
    /// By default, hosting endpoints add the key from <see cref="AgentIsolationKeyProvider"/> to every session key and
    /// reject requests without a key. See <see cref="AgentSessionIsolationOptions"/>.
    /// This does not configure authentication or endpoint authorization.
    /// </remarks>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public static IAgentHostBuilder WithSessionStore(this IAgentHostBuilder builder, AgentSessionStore store, Action<AgentSessionIsolationOptions>? configureIsolation = null)
        => builder.WithSessionStore((sp, key) => store, ServiceLifetime.Singleton, configureIsolation);

    /// <summary>
    /// Configures the agent host builder to use a custom session store implementation for agent sessions.
    /// </summary>
    /// <param name="builder">The agent host builder to configure.</param>
    /// <param name="createAgentSessionStore">A factory function that creates an agent session store instance using the provided service provider and agent
    /// name.</param>
    /// <param name="lifetime">The DI service lifetime for the session store registration. Defaults to <see cref="ServiceLifetime.Singleton"/>
    /// because session stores persist conversation state across requests and are consumed independently of the agent's lifetime.</param>
    /// <param name="configureIsolation">An optional callback that changes the isolation settings of this agent's session store.
    /// By default, the caller's isolation key is added to every session key and is required.</param>
    /// <returns>The same agent host builder instance, enabling further configuration.</returns>
    /// <remarks>
    /// By default, hosting endpoints add the key from <see cref="AgentIsolationKeyProvider"/> to every session key and
    /// reject requests without a key, including when no <see cref="AgentIsolationKeyProvider"/> is registered.
    /// See <see cref="AgentSessionIsolationOptions"/>. Hosts must resolve identity from a trusted
    /// source and separately enforce authentication and authorization at their entry points.
    /// </remarks>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public static IAgentHostBuilder WithSessionStore(this IAgentHostBuilder builder, Func<IServiceProvider, string, AgentSessionStore> createAgentSessionStore, ServiceLifetime lifetime = ServiceLifetime.Singleton, Action<AgentSessionIsolationOptions>? configureIsolation = null)
    {
        builder.Services.AddKeyedService(builder.Name, (sp, key) =>
        {
            Throw.IfNull(key);
            var keyString = key as string;
            Throw.IfNullOrEmpty(keyString);

            return createAgentSessionStore(sp, keyString) ??
                throw new InvalidOperationException($"The agent session store factory did not return a valid {nameof(AgentSessionStore)} instance for key '{keyString}'.");
        }, lifetime);

        // Hosting endpoints read these settings when they build session keys for this agent.
        var isolationOptions = new AgentSessionIsolationOptions();
        configureIsolation?.Invoke(isolationOptions);
        builder.Services.AddKeyedSingleton(builder.Name, isolationOptions);
        return builder;
    }
}
