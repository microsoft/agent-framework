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
    /// <param name="options">
    /// The options for creating the agent, read when the agent is registered.
    /// If <see cref="WorkflowAgentOptions.Name"/> is not specified, the workflow name is used.
    /// </param>
    /// <param name="lifetime">The DI service lifetime for the agent registration. Defaults to <see cref="ServiceLifetime.Singleton"/>.</param>
    /// <returns>An <see cref="IAgentHostBuilder"/> for configuring how the agent is hosted.</returns>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public static IAgentHostBuilder AddAsAIAgent(this IWorkflowHostBuilder builder, WorkflowAgentOptions? options = null, ServiceLifetime lifetime = ServiceLifetime.Singleton)
    {
        var workflowName = builder.Name;
        var agentName = options?.Name ?? workflowName;

        var agentOptions = new WorkflowAgentOptions
        {
            Id = options?.Id,
            Name = agentName,
            Description = options?.Description,
            ExecutionEnvironment = options?.ExecutionEnvironment,
            IncludeExceptionDetails = options?.IncludeExceptionDetails ?? false,
            IncludeWorkflowOutputsInResponse = options?.IncludeWorkflowOutputsInResponse ?? false,
        };

        return builder.HostApplicationBuilder.AddAIAgent(
            agentName,
            (sp, _) => sp.GetRequiredKeyedService<Workflow>(builder.Name).AsAIAgent(agentOptions),
            lifetime);
    }
}
