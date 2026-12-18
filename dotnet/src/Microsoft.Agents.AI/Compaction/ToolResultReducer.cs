// Copyright (c) Microsoft. All rights reserved.

using System.Diagnostics.CodeAnalysis;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Shared.DiagnosticIds;

namespace Microsoft.Agents.AI.Compaction;

/// <summary>
/// Reduces a single <see cref="FunctionResultContent"/> payload during structure-preserving compaction.
/// </summary>
/// <param name="context">
/// Context describing the tool call, tool result, enclosing message group, and current
/// <see cref="CompactionMessageIndex"/> metrics.
/// </param>
/// <param name="cancellationToken">The <see cref="CancellationToken"/> to monitor for cancellation requests.</param>
/// <returns>
/// A replacement <see cref="FunctionResultContent"/> with the same <see cref="ToolResultReductionContext.CallId"/>
/// (typically created via <see cref="ToolResultReductionContext.CreateReducedResult"/>), or
/// <see langword="null"/> to leave the original tool result unchanged.
/// </returns>
[Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
public delegate ValueTask<FunctionResultContent?> ToolResultReducer(
    ToolResultReductionContext context,
    CancellationToken cancellationToken);
