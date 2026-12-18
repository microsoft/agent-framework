// Copyright (c) Microsoft. All rights reserved.

using System.Diagnostics.CodeAnalysis;
using Microsoft.Extensions.Logging;

namespace Microsoft.Agents.AI.A2A;

/// <summary>
/// Extensions for logging <see cref="A2AAgent"/> protocol diagnostics.
/// </summary>
[ExcludeFromCodeCoverage]
internal static partial class A2AAgentLogMessages
{
    /// <summary>
    /// Logs <see cref="A2AAgent"/> falling back to GetTaskAsync after SubscribeToTaskAsync failed with UnsupportedOperation.
    /// </summary>
    [LoggerMessage(
        Level = LogLevel.Warning,
        Message = "Streaming continuation failed; fetching the task instead.")]
    public static partial void LogA2ASubscribeToTaskFallback(
        this ILogger logger);

    /// <summary>
    /// Logs sensitive details of the SubscribeToTaskAsync failure at Trace level.
    /// </summary>
    [LoggerMessage(
        Level = LogLevel.Trace,
        Message = "A2AAgent {AgentId}/{AgentName} SubscribeToTask for task '{TaskId}' failed with UnsupportedOperation: {ErrorMessage}.")]
    public static partial void LogA2ASubscribeToTaskFallbackDetails(
        this ILogger logger,
        string agentId,
        string? agentName,
        string taskId,
        string errorMessage);
}
