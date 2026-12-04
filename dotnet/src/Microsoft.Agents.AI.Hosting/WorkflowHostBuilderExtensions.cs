// Copyright (c) Microsoft. All rights reserved.

using System.Diagnostics.CodeAnalysis;
using Microsoft.Agents.AI.Workflows;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Shared.DiagnosticIds;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Provides extension methods for <see cref="IWorkflowHostBuilder"/> to enable additional workflow configuration scenarios.
/// </summary>
public static class WorkflowHostBuilderExtensions
{
    /// <summary>
    /// Registers the workflow as an AI agent in the dependency injection container.
    /// </summary>
    /// <param name="builder">The <see cref="IWorkflowHostBuilder"/> instance to extend.</param>
    /// <param name="lifetime">The DI service lifetime for the agent registration. Defaults to <see cref="ServiceLifetime.Singleton"/>.</param>
    /// <param name="includeWorkflowOutputsInResponse">If <see langword="true"/>, workflow outputs are included in the agent response.</param>
    /// <returns>An <see cref="IAgentHostBuilder"/> for configuring how the agent is hosted.</returns>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public static IAgentHostBuilder AddAsAIAgent(
        this IWorkflowHostBuilder builder,
        ServiceLifetime lifetime = ServiceLifetime.Singleton,
        bool includeWorkflowOutputsInResponse = false)
        => builder.AddAsAIAgent(name: null, lifetime: lifetime, includeWorkflowOutputsInResponse: includeWorkflowOutputsInResponse);

    /// <summary>
    /// Registers the workflow as an AI agent in the dependency injection container.
    /// </summary>
    /// <param name="builder">The <see cref="IWorkflowHostBuilder"/> instance to extend.</param>
    /// <param name="name">The optional name for the AI agent. If not specified, the workflow name is used.</param>
    /// <param name="lifetime">The DI service lifetime for the agent registration. Defaults to <see cref="ServiceLifetime.Singleton"/>.</param>
    /// <param name="includeWorkflowOutputsInResponse">If <see langword="true"/>, workflow outputs are included in the agent response.</param>
    /// <returns>An <see cref="IAgentHostBuilder"/> for configuring how the agent is hosted.</returns>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public static IAgentHostBuilder AddAsAIAgent(
        this IWorkflowHostBuilder builder,
        string? name,
        ServiceLifetime lifetime = ServiceLifetime.Singleton,
        bool includeWorkflowOutputsInResponse = false)
    {
        var workflowName = builder.Name;
        var agentName = name ?? workflowName;

        return builder.HostApplicationBuilder.AddAIAgent(agentName, (sp, key) =>
            sp.GetRequiredKeyedService<Workflow>(workflowName).AsAIAgent(
                name: key,
                includeWorkflowOutputsInResponse: includeWorkflowOutputsInResponse), lifetime);
    }
}
