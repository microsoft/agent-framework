// Copyright (c) Microsoft. All rights reserved.

using Microsoft.Extensions.Logging;

namespace Microsoft.Agents.AI.Monty.Internal;

internal static partial class MontyLogMessages
{
    [LoggerMessage(
        EventId = 1000,
        Level = LogLevel.Information,
        Message = "Monty execution {ExecutionId} starting: codeBytes={CodeBytes}, tools={ToolCount}, mounts={MountCount}.")]
    public static partial void ExecutionStarting(
        this ILogger logger,
        string executionId,
        int codeBytes,
        int toolCount,
        int mountCount);

    [LoggerMessage(
        EventId = 1001,
        Level = LogLevel.Information,
        Message = "Monty execution {ExecutionId} worker started: processId={ProcessId}, protocolVersion={ProtocolVersion}.")]
    public static partial void WorkerStarted(
        this ILogger logger,
        string executionId,
        int processId,
        uint protocolVersion);

    [LoggerMessage(
        EventId = 1002,
        Level = LogLevel.Information,
        Message = "Monty execution {ExecutionId} filesystem bridge started: processId={ProcessId}, mounts={MountCount}.")]
    public static partial void FileSystemBridgeStarted(
        this ILogger logger,
        string executionId,
        int processId,
        int mountCount);

    [LoggerMessage(
        EventId = 1003,
        Level = LogLevel.Debug,
        Message = "Monty execution {ExecutionId} invoking host tool {ToolName}: callId={CallId}.")]
    public static partial void HostToolStarting(
        this ILogger logger,
        string executionId,
        string toolName,
        uint callId);

    [LoggerMessage(
        EventId = 1004,
        Level = LogLevel.Debug,
        Message = "Monty execution {ExecutionId} completed host tool {ToolName}: callId={CallId}, elapsedMs={ElapsedMilliseconds}.")]
    public static partial void HostToolCompleted(
        this ILogger logger,
        string executionId,
        string toolName,
        uint callId,
        long elapsedMilliseconds);

    [LoggerMessage(
        EventId = 1005,
        Level = LogLevel.Information,
        Message = "Monty execution {ExecutionId} captured files: count={FileCount}, omitted={OmittedCount}, bytes={CapturedBytes}.")]
    public static partial void FilesCaptured(
        this ILogger logger,
        string executionId,
        int fileCount,
        int omittedCount,
        int capturedBytes);

    [LoggerMessage(
        EventId = 1006,
        Level = LogLevel.Information,
        Message = "Monty execution {ExecutionId} completed: elapsedMs={ElapsedMilliseconds}, suspensions={SuspensionCount}, hostToolCalls={HostToolCalls}, stdoutChars={StdoutCharacters}, stderrChars={StderrCharacters}, capturedFiles={CapturedFileCount}.")]
    public static partial void ExecutionCompleted(
        this ILogger logger,
        string executionId,
        long elapsedMilliseconds,
        ulong suspensionCount,
        int hostToolCalls,
        int stdoutCharacters,
        int stderrCharacters,
        int capturedFileCount);

    [LoggerMessage(
        EventId = 1007,
        Level = LogLevel.Warning,
        Message = "Monty execution {ExecutionId} exceeded limit {LimitName}: configured={ConfiguredValue}, observed={ObservedValue}.")]
    public static partial void LimitExceeded(
        this ILogger logger,
        string executionId,
        string limitName,
        string configuredValue,
        string observedValue);

    [LoggerMessage(
        EventId = 1008,
        Level = LogLevel.Error,
        Message = "Monty execution {ExecutionId} failed after {ElapsedMilliseconds} ms: {ErrorType}.")]
    public static partial void ExecutionFailed(
        this ILogger logger,
        string executionId,
        long elapsedMilliseconds,
        string errorType);

    [LoggerMessage(
        EventId = 1009,
        Level = LogLevel.Debug,
        Message = "Monty execution {ExecutionId} filesystem bridge stopped.")]
    public static partial void FileSystemBridgeStopped(this ILogger logger, string executionId);

    [LoggerMessage(
        EventId = 1010,
        Level = LogLevel.Debug,
        Message = "Monty context prepared: tools={ToolCount}, mounts={MountCount}, approvalRequired={ApprovalRequired}.")]
    public static partial void ContextPrepared(
        this ILogger logger,
        int toolCount,
        int mountCount,
        bool approvalRequired);

    [LoggerMessage(
        EventId = 1011,
        Level = LogLevel.Warning,
        Message = "Monty execution {ExecutionId} host tool {ToolName} failed: callId={CallId}, errorType={ErrorType}.")]
    public static partial void HostToolFailed(this ILogger logger, string executionId, string toolName, uint callId, string errorType);

    [LoggerMessage(
        EventId = 1012,
        Level = LogLevel.Warning,
        Message = "Monty process {ProcessId} cleanup failed: {ErrorType}.")]
    public static partial void ProcessCleanupFailed(this ILogger logger, int processId, string errorType);

    [LoggerMessage(
        EventId = 1013,
        Level = LogLevel.Warning,
        Message = "Monty execution {ExecutionId} encountered {FailureCount} host cancellation callback failures.")]
    public static partial void ToolCancellationFailed(this ILogger logger, string executionId, int failureCount);
}
