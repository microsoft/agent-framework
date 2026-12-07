// Copyright (c) Microsoft. All rights reserved.

using System.Diagnostics.CodeAnalysis;
using Microsoft.Extensions.Hosting;
using Microsoft.Shared.DiagnosticIds;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Represents a builder for a workflow registered in a hosting environment.
/// </summary>
[Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
public interface IWorkflowHostBuilder
{
    /// <summary>
    /// Gets the name of the workflow being configured.
    /// </summary>
    string Name { get; }

    /// <summary>
    /// Gets the application host builder for configuring additional services.
    /// </summary>
    IHostApplicationBuilder HostApplicationBuilder { get; }
}
