// Copyright (c) Microsoft. All rights reserved.

using System.Diagnostics.CodeAnalysis;
using Microsoft.Extensions.AI;
using Microsoft.Shared.DiagnosticIds;

namespace Microsoft.Agents.AI.Workflows;

/// <summary>
/// Provides options for creating an <see cref="AIAgent"/> backed by a workflow.
/// </summary>
[Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
public sealed class WorkflowAgentOptions
{
    /// <summary>
    /// Gets or sets the unique identifier of the agent. If not specified, the agent generates one.
    /// </summary>
    public string? Id { get; set; }

    /// <summary>
    /// Gets or sets the name of the agent.
    /// </summary>
    public string? Name { get; set; }

    /// <summary>
    /// Gets or sets the description of the agent.
    /// </summary>
    public string? Description { get; set; }

    /// <summary>
    /// Gets or sets the environment used to run the workflow. If not specified, the agent uses
    /// <see cref="InProcessExecution.Concurrent"/> when the workflow supports concurrent runs,
    /// or <see cref="InProcessExecution.OffThread"/> otherwise.
    /// </summary>
    public IWorkflowExecutionEnvironment? ExecutionEnvironment { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether exception messages are included in the agent's <see cref="ErrorContent"/>.
    /// Defaults to <see langword="false"/>.
    /// </summary>
    public bool IncludeExceptionDetails { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether outgoing workflow outputs are included in the agent's responses.
    /// Defaults to <see langword="false"/>.
    /// </summary>
    public bool IncludeWorkflowOutputsInResponse { get; set; }
}
