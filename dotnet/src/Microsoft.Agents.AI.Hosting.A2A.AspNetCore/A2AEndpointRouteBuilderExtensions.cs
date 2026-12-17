// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Diagnostics.CodeAnalysis;
using A2A;
using A2A.AspNetCore;
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.Hosting;
using Microsoft.Agents.AI.Hosting.A2A;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Shared.DiagnosticIds;

namespace Microsoft.AspNetCore.Builder;

/// <summary>
/// Provides extension methods for mapping A2A protocol endpoints for AI agents.
/// </summary>
[Experimental(DiagnosticIds.Experiments.AIResponseContinuations)]
public static class A2AEndpointRouteBuilderExtensions
{
    /// <summary>
    /// Maps A2A HTTP+JSON endpoints for the specified agent to the given path.
    /// An <see cref="A2AServer"/> for the agent must be registered first by calling
    /// <c>AddA2AServer</c> during service registration.
    /// </summary>
    /// <param name="endpoints">The <see cref="IEndpointRouteBuilder"/> to add the A2A endpoints to.</param>
    /// <param name="agentBuilder">The configuration builder for the agent.</param>
    /// <param name="path">The route path prefix for A2A endpoints.</param>
    /// <returns>An <see cref="IEndpointConventionBuilder"/> for further endpoint configuration.</returns>
    /// <remarks>
    /// See <see cref="MapA2AHttpJson(IEndpointRouteBuilder, string, string)"/> for endpoint authorization
    /// and caller isolation requirements.
    /// </remarks>
    public static IEndpointConventionBuilder MapA2AHttpJson(this IEndpointRouteBuilder endpoints, IAgentHostBuilder agentBuilder, string path)
    {
        ArgumentNullException.ThrowIfNull(agentBuilder);

        return endpoints.MapA2AHttpJson(agentBuilder.Name, path);
    }

    /// <summary>
    /// Maps A2A HTTP+JSON endpoints for the specified agent to the given path.
    /// An <see cref="A2AServer"/> for the agent must be registered first by calling
    /// <c>AddA2AServer</c> during service registration.
    /// </summary>
    /// <param name="endpoints">The <see cref="IEndpointRouteBuilder"/> to add the A2A endpoints to.</param>
    /// <param name="agent">The agent whose name identifies the registered A2A server.</param>
    /// <param name="path">The route path prefix for A2A endpoints.</param>
    /// <returns>An <see cref="IEndpointConventionBuilder"/> for further endpoint configuration.</returns>
    /// <remarks>
    /// See <see cref="MapA2AHttpJson(IEndpointRouteBuilder, string, string)"/> for endpoint authorization
    /// and caller isolation requirements.
    /// </remarks>
    public static IEndpointConventionBuilder MapA2AHttpJson(this IEndpointRouteBuilder endpoints, AIAgent agent, string path)
    {
        ArgumentNullException.ThrowIfNull(agent);
        ArgumentException.ThrowIfNullOrWhiteSpace(agent.Name, nameof(agent) + "." + nameof(agent.Name));

        return endpoints.MapA2AHttpJson(agent.Name, path);
    }

    /// <summary>
    /// Maps A2A HTTP+JSON endpoints for the agent with the specified name to the given path.
    /// An <see cref="A2AServer"/> for the agent must be registered first by calling
    /// <c>AddA2AServer</c> during service registration.
    /// </summary>
    /// <param name="endpoints">The <see cref="IEndpointRouteBuilder"/> to add the A2A endpoints to.</param>
    /// <param name="agentName">The name of the agent to use for A2A protocol integration.</param>
    /// <param name="path">The route path prefix for A2A endpoints.</param>
    /// <returns>An <see cref="IEndpointConventionBuilder"/> for further endpoint configuration.</returns>
    /// <remarks>
    /// This method does not require authorization automatically. Configure authentication and enforce
    /// endpoint authorization, for example with <c>RequireAuthorization()</c> on the returned builder.
    /// The default server rejects task operations and requires no task store registration.
    /// Multi-user hosts need an <see cref="IsolationKeyProvider"/> to isolate retained sessions
    /// and any tasks produced by a custom handler. For claims-based isolation, register
    /// <c>UseClaimsBasedAgentIsolation(...)</c> from
    /// <c>Microsoft.Agents.AI.Hosting.AspNetCore</c>, using a claim that uniquely identifies the caller.
    /// Protect each enabled protocol binding, not just one of the HTTP+JSON and JSON-RPC endpoints.
    /// </remarks>
    public static IEndpointConventionBuilder MapA2AHttpJson(this IEndpointRouteBuilder endpoints, string agentName, string path)
    {
        ArgumentNullException.ThrowIfNull(endpoints);
        ArgumentException.ThrowIfNullOrWhiteSpace(agentName);
        ArgumentException.ThrowIfNullOrWhiteSpace(path);

        var a2aServer = endpoints.ServiceProvider.GetKeyedService<A2AServer>(agentName)
            ?? throw new InvalidOperationException(
                $"No A2AServer is registered for agent '{agentName}'. " +
                $"Call services.AddA2AServer(\"{agentName}\") or agentBuilder.AddA2AServer() during service registration to register one.");

        IEndpointConventionBuilder endpoint = endpoints.MapHttpA2A(a2aServer, path);
        ConfigureIsolationKeyCapture(endpoint, a2aServer);
        MarkFeatureUsed();
        return endpoint;
    }

    /// <summary>
    /// Maps A2A JSON-RPC endpoints for the specified agent to the given path.
    /// An <see cref="A2AServer"/> for the agent must be registered first by calling
    /// <c>AddA2AServer</c> during service registration.
    /// </summary>
    /// <param name="endpoints">The <see cref="IEndpointRouteBuilder"/> to add the A2A endpoints to.</param>
    /// <param name="agentBuilder">The configuration builder for the agent.</param>
    /// <param name="path">The route path prefix for A2A endpoints.</param>
    /// <returns>An <see cref="IEndpointConventionBuilder"/> for further endpoint configuration.</returns>
    /// <remarks>
    /// See <see cref="MapA2AHttpJson(IEndpointRouteBuilder, string, string)"/> for endpoint authorization
    /// and caller isolation requirements, which also apply to this JSON-RPC binding.
    /// </remarks>
    public static IEndpointConventionBuilder MapA2AJsonRpc(this IEndpointRouteBuilder endpoints, IAgentHostBuilder agentBuilder, string path)
    {
        ArgumentNullException.ThrowIfNull(agentBuilder);

        return endpoints.MapA2AJsonRpc(agentBuilder.Name, path);
    }

    /// <summary>
    /// Maps A2A JSON-RPC endpoints for the specified agent to the given path.
    /// An <see cref="A2AServer"/> for the agent must be registered first by calling
    /// <c>AddA2AServer</c> during service registration.
    /// </summary>
    /// <param name="endpoints">The <see cref="IEndpointRouteBuilder"/> to add the A2A endpoints to.</param>
    /// <param name="agent">The agent whose name identifies the registered A2A server.</param>
    /// <param name="path">The route path prefix for A2A endpoints.</param>
    /// <returns>An <see cref="IEndpointConventionBuilder"/> for further endpoint configuration.</returns>
    /// <remarks>
    /// See <see cref="MapA2AHttpJson(IEndpointRouteBuilder, string, string)"/> for endpoint authorization
    /// and caller isolation requirements, which also apply to this JSON-RPC binding.
    /// </remarks>
    public static IEndpointConventionBuilder MapA2AJsonRpc(this IEndpointRouteBuilder endpoints, AIAgent agent, string path)
    {
        ArgumentNullException.ThrowIfNull(agent);
        ArgumentException.ThrowIfNullOrWhiteSpace(agent.Name, nameof(agent) + "." + nameof(agent.Name));

        return endpoints.MapA2AJsonRpc(agent.Name, path);
    }

    /// <summary>
    /// Maps A2A JSON-RPC endpoints for the agent with the specified name to the given path.
    /// An <see cref="A2AServer"/> for the agent must be registered first by calling
    /// <c>AddA2AServer</c> during service registration.
    /// </summary>
    /// <param name="endpoints">The <see cref="IEndpointRouteBuilder"/> to add the A2A endpoints to.</param>
    /// <param name="agentName">The name of the agent to use for A2A protocol integration.</param>
    /// <param name="path">The route path prefix for A2A endpoints.</param>
    /// <returns>An <see cref="IEndpointConventionBuilder"/> for further endpoint configuration.</returns>
    /// <remarks>
    /// See <see cref="MapA2AHttpJson(IEndpointRouteBuilder, string, string)"/> for endpoint authorization
    /// and caller isolation requirements, which also apply to this JSON-RPC binding.
    /// </remarks>
    public static IEndpointConventionBuilder MapA2AJsonRpc(this IEndpointRouteBuilder endpoints, string agentName, string path)
    {
        ArgumentNullException.ThrowIfNull(endpoints);
        ArgumentException.ThrowIfNullOrWhiteSpace(agentName);
        ArgumentException.ThrowIfNullOrWhiteSpace(path);

        var a2aServer = endpoints.ServiceProvider.GetKeyedService<A2AServer>(agentName)
            ?? throw new InvalidOperationException(
                $"No A2AServer is registered for agent '{agentName}'. " +
                $"Call services.AddA2AServer(\"{agentName}\") or agentBuilder.AddA2AServer() during service registration to register one.");

        IEndpointConventionBuilder endpoint = endpoints.MapA2A(a2aServer, path);
        ConfigureIsolationKeyCapture(endpoint, a2aServer);
        MarkFeatureUsed();
        return endpoint;
    }

    private static void ConfigureIsolationKeyCapture(IEndpointConventionBuilder endpoint, A2AServer a2aServer)
    {
        endpoint.Finally(endpointBuilder =>
        {
            RequestDelegate? innerDelegate = endpointBuilder.RequestDelegate;
            if (innerDelegate is null)
            {
                return;
            }

            endpointBuilder.RequestDelegate = async httpContext =>
            {
                // Skip provider evaluation completely when the agent explicitly disabled session isolation.
                if (a2aServer is IA2AIsolationPolicy { IsIsolationDisabled: true })
                {
                    await innerDelegate(httpContext).ConfigureAwait(false);
                    return;
                }

                // Resolve from RequestServices per request so scoped providers work consistently with
                // AG-UI and OpenAI, while still honoring an explicit provider on a pre-wrapped task store.
                IsolationKeyProvider? provider = (a2aServer as IA2AIsolationPolicy)?.OverrideKeyProvider
                    ?? httpContext.RequestServices.GetService<IsolationKeyProvider>();
                if (provider is null)
                {
                    await innerDelegate(httpContext).ConfigureAwait(false);
                    return;
                }

                // Resolve the isolation key eagerly from the active HttpContext before A2A.AspNetCore
                // dispatches into external IA2ARequestHandler / ITaskStore contracts that do not carry a
                // caller context parameter. Only the immutable resolved key crosses that boundary so
                // HttpContext is never held in ambient state and detached runs retain the caller's key.
                string? isolationKey = await provider.GetIsolationKeyAsync(
                    httpContext.ToIsolationKeyContext(),
                    httpContext.RequestAborted).ConfigureAwait(false);

                using (A2AIsolationKeyScope.Push(isolationKey))
                {
                    await innerDelegate(httpContext).ConfigureAwait(false);
                }
            };
        });
    }

    private static void MarkFeatureUsed()
    {
#pragma warning disable MAAI001
        FeatureUsage.MarkUsed((int)FeatureIndex.HostingA2A);
#pragma warning restore MAAI001
    }
}
