// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Diagnostics.CodeAnalysis;
using System.Threading;
using System.Threading.Tasks;
using A2A;
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.Hosting;
using Microsoft.Agents.AI.Hosting.A2A;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Shared.DiagnosticIds;

namespace Microsoft.Extensions.DependencyInjection;

/// <summary>
/// Provides extension methods for registering A2A server instances in the dependency injection container.
/// </summary>
[Experimental(DiagnosticIds.Experiments.AIResponseContinuations)]
public static class A2AServerServiceCollectionExtensions
{
    /// <summary>
    /// Registers an <see cref="A2AServer"/> in the dependency injection container, keyed by the agent name
    /// specified in the <paramref name="agentBuilder"/>. This method only registers the server; to expose it
    /// as an HTTP endpoint, call one of the <c>MapA2AHttpJson</c> or <c>MapA2AJsonRpc</c> endpoint mapping
    /// methods during application startup.
    /// </summary>
    /// <param name="agentBuilder">The agent builder whose name identifies the agent.</param>
    /// <param name="configureOptions">An optional callback to configure <see cref="A2AServerRegistrationOptions"/>.</param>
    /// <returns>The <paramref name="agentBuilder"/> for chaining.</returns>
    /// <remarks>
    /// <para>
    /// The default handler returns messages, rejects task operations, and does not resolve a
    /// registered <see cref="ITaskStore"/>.
    /// </para>
    /// <para>
    /// When a custom <see cref="IAgentHandler"/> is registered under the agent name, the server uses
    /// the task store registered under that name or an in-memory task store.
    /// </para>
    /// <para>
    /// A <c>contextId</c> is a conversation lookup identifier, not proof of ownership.
    /// Multi-user hosts must derive isolation keys from a trusted caller identity, for example by
    /// registering <c>UseClaimsBasedAgentIsolation(...)</c>
    /// from <c>Microsoft.Agents.AI.Hosting.AspNetCore</c> with a claim that uniquely identifies the caller
    /// and mapping HTTP endpoints through <c>MapA2AHttpJson</c> or <c>MapA2AJsonRpc</c> (or attaching
    /// <c>WithA2AIsolation(...)</c> when mapping directly with <c>A2A.AspNetCore</c>'s <c>MapHttpA2A</c> or <c>MapA2A</c>).
    /// The server uses the <see cref="IsolationKeyProvider"/> to scope the session store for
    /// the default handler or the task store for a custom handler. Custom handlers must isolate
    /// any state they manage themselves.
    /// </para>
    /// <para>
    /// Isolation does not configure authentication or endpoint authorization. HTTP hosts must configure
    /// an authentication scheme and enforce authorization on each mapped A2A binding, for example
    /// with <c>RequireAuthorization()</c>.
    /// </para>
    /// </remarks>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public static IAgentHostBuilder AddA2AServer(this IAgentHostBuilder agentBuilder, Action<A2AServerRegistrationOptions>? configureOptions = null)
    {
        ArgumentNullException.ThrowIfNull(agentBuilder);

        agentBuilder.Services.AddA2AServer(agentBuilder.Name, configureOptions);

        return agentBuilder;
    }

    /// <summary>
    /// Registers an <see cref="A2AServer"/> in the dependency injection container, keyed by the specified
    /// agent name. This method only registers the server; to expose it as an HTTP endpoint, call one of the
    /// <c>MapA2AHttpJson</c> or <c>MapA2AJsonRpc</c> endpoint mapping methods during application startup.
    /// </summary>
    /// <param name="builder">The host application builder to configure.</param>
    /// <param name="agentName">The name of the agent to create an A2A server for.</param>
    /// <param name="configureOptions">An optional callback to configure <see cref="A2AServerRegistrationOptions"/>.</param>
    /// <returns>The <paramref name="builder"/> for chaining.</returns>
    /// <remarks>
    /// See <see cref="AddA2AServer(IAgentHostBuilder, Action{A2AServerRegistrationOptions}?)"/>
    /// for default message handling and guidance on multi-user hosts.
    /// </remarks>
    public static IHostApplicationBuilder AddA2AServer(this IHostApplicationBuilder builder, string agentName, Action<A2AServerRegistrationOptions>? configureOptions = null)
    {
        ArgumentNullException.ThrowIfNull(builder);

        builder.Services.AddA2AServer(agentName, configureOptions);

        return builder;
    }

    /// <summary>
    /// Registers an <see cref="A2AServer"/> in the dependency injection container for the specified
    /// <see cref="AIAgent"/> instance, keyed by the agent's <see cref="AIAgent.Name"/>. This method only
    /// registers the server; to expose it as an HTTP endpoint, call one of the <c>MapA2AHttpJson</c> or
    /// <c>MapA2AJsonRpc</c> endpoint mapping methods during application startup.
    /// </summary>
    /// <param name="builder">The host application builder to configure.</param>
    /// <param name="agent">The agent instance to create an A2A server for.</param>
    /// <param name="configureOptions">An optional callback to configure <see cref="A2AServerRegistrationOptions"/>.</param>
    /// <returns>The <paramref name="builder"/> for chaining.</returns>
    /// <remarks>
    /// See <see cref="AddA2AServer(IAgentHostBuilder, Action{A2AServerRegistrationOptions}?)"/>
    /// for default message handling and guidance on multi-user hosts.
    /// </remarks>
    public static IHostApplicationBuilder AddA2AServer(this IHostApplicationBuilder builder, AIAgent agent, Action<A2AServerRegistrationOptions>? configureOptions = null)
    {
        ArgumentNullException.ThrowIfNull(builder);

        builder.Services.AddA2AServer(agent, configureOptions);

        return builder;
    }

    /// <summary>
    /// Registers an <see cref="A2AServer"/> in the dependency injection container, keyed by the specified
    /// agent name. This method only registers the server; to expose it as an HTTP endpoint, call one of the
    /// <c>MapA2AHttpJson</c> or <c>MapA2AJsonRpc</c> endpoint mapping methods during application startup.
    /// </summary>
    /// <param name="services">The service collection to add the A2A server to.</param>
    /// <param name="agentName">The name of the agent to create an A2A server for.</param>
    /// <param name="configureOptions">An optional callback to configure <see cref="A2AServerRegistrationOptions"/>.</param>
    /// <returns>The <paramref name="services"/> for chaining.</returns>
    /// <remarks>
    /// See <see cref="AddA2AServer(IAgentHostBuilder, Action{A2AServerRegistrationOptions}?)"/>
    /// for default message handling and guidance on multi-user hosts.
    /// </remarks>
    public static IServiceCollection AddA2AServer(this IServiceCollection services, string agentName, Action<A2AServerRegistrationOptions>? configureOptions = null)
    {
        ArgumentNullException.ThrowIfNull(services);
        ArgumentException.ThrowIfNullOrWhiteSpace(agentName);

        A2AServerRegistrationOptions? options = null;
        if (configureOptions is not null)
        {
            options = new A2AServerRegistrationOptions();
            configureOptions(options);
        }

        services.AddKeyedSingleton(agentName, (sp, _) =>
        {
            var agent = sp.GetRequiredKeyedService<AIAgent>(agentName);
            return CreateA2AServer(sp, agent, options);
        });

        return services;
    }

    /// <summary>
    /// Registers an <see cref="A2AServer"/> in the dependency injection container for the specified
    /// <see cref="AIAgent"/> instance, keyed by the agent's <see cref="AIAgent.Name"/>. This method only
    /// registers the server; to expose it as an HTTP endpoint, call one of the <c>MapA2AHttpJson</c> or
    /// <c>MapA2AJsonRpc</c> endpoint mapping methods during application startup.
    /// </summary>
    /// <param name="services">The service collection to add the A2A server to.</param>
    /// <param name="agent">The agent instance to create an A2A server for.</param>
    /// <param name="configureOptions">An optional callback to configure <see cref="A2AServerRegistrationOptions"/>.</param>
    /// <returns>The <paramref name="services"/> for chaining.</returns>
    /// <remarks>
    /// See <see cref="AddA2AServer(IAgentHostBuilder, Action{A2AServerRegistrationOptions}?)"/>
    /// for default message handling and guidance on multi-user hosts.
    /// </remarks>
    public static IServiceCollection AddA2AServer(this IServiceCollection services, AIAgent agent, Action<A2AServerRegistrationOptions>? configureOptions = null)
    {
        ArgumentNullException.ThrowIfNull(services);
        ArgumentNullException.ThrowIfNull(agent);
        ArgumentException.ThrowIfNullOrWhiteSpace(agent.Name, nameof(agent) + "." + nameof(agent.Name));

        A2AServerRegistrationOptions? options = null;
        if (configureOptions is not null)
        {
            options = new A2AServerRegistrationOptions();
            configureOptions(options);
        }

        services.AddKeyedSingleton(agent.Name, (sp, _) => CreateA2AServer(sp, agent, options));

        return services;
    }

    private static A2AServer CreateA2AServer(IServiceProvider serviceProvider, AIAgent agent, A2AServerRegistrationOptions? options)
    {
        // Detect whether an IsolationKeyProvider is registered without resolving it from the root
        // service provider, so scoped providers do not fail DI scope validation when A2AServer is a singleton.
        IServiceProviderIsService? serviceChecker = serviceProvider.GetService<IServiceProviderIsService>();
        bool hasIsolationKeyProvider = serviceChecker is not null
            ? serviceChecker.IsService(typeof(IsolationKeyProvider))
            : serviceProvider.GetService<IsolationKeyProvider>() is not null;
        IServiceScopeFactory? scopeFactory = serviceProvider.GetService<IServiceScopeFactory>();
        Func<CancellationToken, ValueTask<string?>>? resolveFallbackKeyAsync = hasIsolationKeyProvider
            ? ct => ResolveKeyOutsideHttpAsync(serviceProvider, scopeFactory, IsolationKeyContext.Empty, ct)
            : null;
        var logger = (serviceProvider.GetService<ILoggerFactory>() ?? NullLoggerFactory.Instance).CreateLogger<A2AServer>();

        var agentHandler = serviceProvider.GetKeyedService<IAgentHandler>(agent.Name);
        if (agentHandler is null)
        {
            // Without a registered store, sessions are ephemeral, but isolation rules still apply.
            var agentSessionStore = serviceProvider.GetKeyedService<AgentSessionStore>(agent.Name) ?? new NoopAgentSessionStore();
            var isolationFactory = IsolationKeyScopedAgentSessionStoreFactory.CreateForDeferredProvider(
                serviceProvider,
                agent.Name,
                hasIsolationKeyProvider,
                resolveKeyAsync: (ctx, ct) => ResolveKeyOutsideHttpAsync(serviceProvider, scopeFactory, ctx, ct));

            return new MessageOnlyA2AServer(
                new A2AAgentHandler(agent, agentSessionStore, isolationFactory, AgentRunMode.ReturnMessage),
                logger,
                options?.ServerOptions,
                resolveFallbackKeyAsync: isolationFactory.IsDisabled ? null : resolveFallbackKeyAsync,
                isolationDisabled: isolationFactory.IsDisabled);
        }

        ITaskStore taskStore = serviceProvider.GetKeyedService<ITaskStore>(agent.Name) ?? new InMemoryTaskStore();
        IsolationKeyProvider? overrideTaskProvider = null;

        if (taskStore is IsolationKeyScopedTaskStore existingScopedTaskStore)
        {
            overrideTaskProvider = existingScopedTaskStore.KeyProvider;
        }
        else
        {
            taskStore = IsolationKeyScopedTaskStore.CreateWithDeferredProvider(taskStore, resolveFallbackKeyAsync, strict: hasIsolationKeyProvider);
        }

        Func<CancellationToken, ValueTask<string?>>? effectiveTaskFallbackKeyAsync = overrideTaskProvider is not null
            ? ct => overrideTaskProvider.GetIsolationKeyAsync(IsolationKeyContext.Empty, ct)
            : resolveFallbackKeyAsync;
        if (effectiveTaskFallbackKeyAsync is null)
        {
            return new A2AServer(
                agentHandler,
                taskStore,
                new ChannelEventNotifier(),
                logger,
                options?.ServerOptions);
        }

        bool taskStoreStrict = taskStore is IsolationKeyScopedTaskStore scopedTaskStore
            ? scopedTaskStore.IsStrict
            : hasIsolationKeyProvider;

        // Capture the caller's isolation key before execution can detach from direct non-HTTP calls,
        // and enforce strict isolation before custom handlers execute.
        return new IsolationKeyCapturingA2AServer(
            agentHandler,
            taskStore,
            new ChannelEventNotifier(),
            logger,
            effectiveTaskFallbackKeyAsync,
            taskStoreStrict,
            overrideTaskProvider,
            options?.ServerOptions);
    }

    private static async ValueTask<string?> ResolveKeyOutsideHttpAsync(
        IServiceProvider rootServices,
        IServiceScopeFactory? scopeFactory,
        IsolationKeyContext context,
        CancellationToken cancellationToken)
    {
        if (scopeFactory is not null)
        {
            AsyncServiceScope scope = scopeFactory.CreateAsyncScope();
            await using (scope.ConfigureAwait(false))
            {
                IsolationKeyProvider? provider = scope.ServiceProvider.GetService<IsolationKeyProvider>();
                if (provider is null)
                {
                    return null;
                }

                IsolationKeyContext effectiveContext = context.Services is not null
                    ? context
                    : new IsolationKeyContext(context.User, scope.ServiceProvider, context.RawRepresentation, context.AdditionalProperties);
                return await provider.GetIsolationKeyAsync(effectiveContext, cancellationToken).ConfigureAwait(false);
            }
        }

        IsolationKeyProvider? rootProvider = rootServices.GetService<IsolationKeyProvider>();
        if (rootProvider is null)
        {
            return null;
        }

        IsolationKeyContext rootContext = context.Services is not null
            ? context
            : new IsolationKeyContext(context.User, rootServices, context.RawRepresentation, context.AdditionalProperties);
        return await rootProvider.GetIsolationKeyAsync(rootContext, cancellationToken).ConfigureAwait(false);
    }
}
