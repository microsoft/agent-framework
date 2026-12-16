// Copyright (c) Microsoft. All rights reserved.

using System.Diagnostics.CodeAnalysis;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Shared.DiagnosticIds;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Configures how a registered <see cref="AIAgent"/> is hosted, such as its session store and protocol servers.
/// </summary>
/// <remarks>
/// The builder does not configure the agent itself. Build the agent completely, including its tools, in the
/// factory passed to the registration method.
/// </remarks>
[Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
public interface IAgentHostBuilder
{
    /// <summary>
    /// Gets the name of the agent. Hosting services for the agent are registered under this name.
    /// </summary>
    string Name { get; }

    /// <summary>
    /// Gets the service collection that hosting services are registered in.
    /// </summary>
    IServiceCollection Services { get; }
}
