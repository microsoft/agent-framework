// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Google.Protobuf;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Monty.V1;

namespace Microsoft.Agents.AI.Monty.Internal;

/// <summary>One invocation owns a fresh worker session and, only for mounted files, a filesystem bridge.</summary>
internal sealed class MontyProtocolClient(
    MontyCodeActProviderOptions options,
    MontyExecutor.RunSnapshot snapshot,
    bool approvalRequired,
    ILogger logger,
    MontyExecutor.MountTurn? turn)
{
    private const uint ProtocolVersion = 9;
    private readonly string _executionId = Guid.NewGuid().ToString("N");
    private readonly StringBuilder _stdout = new();
    private readonly StringBuilder _stderr = new();
    private ulong _suspensions;
    private TimeSpan _sleepUsed;

    internal sealed record ExecutionResult(
        string Stdout,
        string Stderr,
        JsonElement Output,
        List<AIContent> CapturedFiles);

    public async Task<ExecutionResult> RunAsync(string code, CancellationToken deadline, CancellationToken cancellationToken)
    {
        using var activity = MontyTelemetry.ActivitySource.StartActivity("monty.execute_code");
        var stopwatch = Stopwatch.StartNew();
        int codeBytes = Encoding.UTF8.GetByteCount(code);
        var calls = new MontyHostCalls(options, snapshot.Tools, approvalRequired, logger, this._executionId);
        logger.ExecutionStarting(this._executionId, codeBytes, snapshot.Tools.Count, snapshot.FileMounts.Count);
        activity?.SetTag("monty.protocol.version", ProtocolVersion);
        activity?.SetTag("monty.code.bytes", codeBytes);
        activity?.SetTag("monty.tools.count", snapshot.Tools.Count);
        activity?.SetTag("monty.mounts.count", snapshot.FileMounts.Count);

        var toolCancellation = new CancellationTokenSource();
        try
        {
            if (codeBytes > options.MaxCodeBytes)
            {
                logger.LimitExceeded(this._executionId, nameof(options.MaxCodeBytes),
                    options.MaxCodeBytes.ToString(CultureInfo.InvariantCulture), codeBytes.ToString(CultureInfo.InvariantCulture));
                throw new InvalidOperationException($"Generated code exceeded the {options.MaxCodeBytes}-byte limit.");
            }

            calls.ValidateApproval();
            var result = await this.ExecuteAsync(code, calls, activity, toolCancellation.Token, deadline).ConfigureAwait(false);
            int fileCount = result.CapturedFiles.OfType<DataContent>().Count();
            activity?.SetTag("monty.captured_files.count", fileCount);
            activity?.SetStatus(ActivityStatusCode.Ok);
            logger.ExecutionCompleted(this._executionId, stopwatch.ElapsedMilliseconds, this._suspensions, calls.Invoked,
                result.Stdout.Length, result.Stderr.Length, fileCount);
            return result;
        }
        catch (System.Exception ex) when (deadline.IsCancellationRequested && ex is OperationCanceledException or IOException or Win32Exception)
        {
            if (cancellationToken.IsCancellationRequested)
            {
                logger.ExecutionFailed(this._executionId, stopwatch.ElapsedMilliseconds, nameof(OperationCanceledException));
                cancellationToken.ThrowIfCancellationRequested();
            }
            var error = new TimeoutException($"Monty execution exceeded the parent timeout of {options.RequestTimeout}.");
            MontyTelemetry.RecordError(activity, error);
            logger.ExecutionFailed(this._executionId, stopwatch.ElapsedMilliseconds, nameof(TimeoutException));
            throw error;
        }
        catch (System.Exception ex)
        {
            MontyTelemetry.RecordError(activity, ex);
            logger.ExecutionFailed(this._executionId, stopwatch.ElapsedMilliseconds, ex.GetType().Name);
            if (!options.IncludeDetailedErrors && ex is IOException or Win32Exception or UnauthorizedAccessException or JsonException)
            {
                throw new InvalidOperationException("Monty could not start or communicate with a native process.");
            }
            throw;
        }
        finally
        {
            // Host cancellation callbacks must not block the protocol deadline or workspace release.
            _ = DisposeToolsAsync();
        }

        async Task DisposeToolsAsync()
        {
            try
            {
                if (calls.HasPendingCalls)
                {
                    await toolCancellation.CancelAsync().ConfigureAwait(false);
                }
            }
            catch (AggregateException ex)
            {
                logger.ToolCancellationFailed(this._executionId, ex.InnerExceptions.Count);
            }
            finally
            {
                toolCancellation.Dispose();
            }
        }
    }

    private async Task<ExecutionResult> ExecuteAsync(
        string code, MontyHostCalls calls, Activity? activity, CancellationToken toolToken, CancellationToken cancellationToken)
    {
        var configure = new Configure
        {
            ScriptName = "codeact.py",
            Limits = CreateResourceLimits(options.ResourceLimits),
            TypeCheck = !options.TypeCheckingDisabled,
            TypeCheckFormat = TypeCheckFormat.Concise,
            ProtocolVersion = ProtocolVersion,
            MontyVersion = "agent-framework-dotnet",
            Feed = InstructionBuilder.BuildPrelude(snapshot.Tools),
        };
        if (configure.TypeCheck)
        {
            configure.TypeCheckStubs = InstructionBuilder.BuildTypeStubs(snapshot.Tools);
        }
        var setup = this.Encode(new ClientRequest { Configure = configure });
        var frame = this.Encode(new ClientRequest
        {
            Feed = new Feed
            {
                Code = code,
                Cwd = snapshot.FileMounts.Count == 0 ? "/" : snapshot.FileMounts[0].MountPath,
                Values = new Arena(),
            },
        });
        var bridgeConfig = snapshot.FileMounts.Count == 0 ? default
            : FileSystemBridgeClient.BuildConfiguration(options, snapshot.FileMounts);
        string executable = MontyRuntimeResolver.ResolveMontyExecutable(options.MontyExecutablePath);
        string? bridgePath = snapshot.FileMounts.Count == 0 ? null
            : MontyRuntimeResolver.ResolveFileSystemBridgeExecutable(options.FileSystemBridgeExecutablePath);
        activity?.SetTag("monty.worker.sha256", MontyTelemetry.GetBinarySha256(executable));
        if (bridgePath is not null)
        {
            activity?.SetTag("monty.fs_bridge.sha256", MontyTelemetry.GetBinarySha256(bridgePath));
        }

        cancellationToken.ThrowIfCancellationRequested();
#pragma warning disable CA2007 // Both disposals use ConfigureAwait(false) internally.
        await using var bridge = bridgePath is null ? null : new MontyProcess(bridgePath, options, logger,
            privateTemp: snapshot.FileMounts.Any(static mount => mount.Mode == MontyFileMountMode.Memory));
        var fileSystem = bridge is null ? null
            : new FileSystemBridgeClient(bridge, options, snapshot.FileMounts, logger, this._executionId);
        if (fileSystem is not null)
        {
            await fileSystem.ConfigureAsync(bridgeConfig, cancellationToken).ConfigureAwait(false);
        }

        cancellationToken.ThrowIfCancellationRequested();
        await using var worker = new MontyProcess(executable, options, logger, "subprocess");
#pragma warning restore CA2007
        logger.WorkerStarted(this._executionId, worker.Id, ProtocolVersion);

        var ready = await this.ExchangeAsync(worker, setup, cancellationToken).ConfigureAwait(false);
        if (ready.KindCase != WorkerEvent.KindOneofCase.Complete)
        {
            throw new InvalidOperationException("Monty failed to initialize host functions.");
        }

        while (true)
        {
            var response = await this.ExchangeAsync(worker, frame, cancellationToken).ConfigureAwait(false);
            if (response.KindCase == WorkerEvent.KindOneofCase.Complete)
            {
                var output = MontyValueConverter.Decode(response.Complete.Values, response.Complete.Value, options.MaxResultBytes);
                var shutdown = await this.ExchangeAsync(worker, this.Encode(new ClientRequest { Shutdown = new Shutdown() }), cancellationToken).ConfigureAwait(false);
                if (shutdown.KindCase != WorkerEvent.KindOneofCase.Ok)
                {
                    throw new InvalidOperationException("Monty did not acknowledge shutdown.");
                }
                await worker.WaitForExitAsync(cancellationToken).ConfigureAwait(false);
                List<AIContent> files = [];
                if (fileSystem is not null)
                {
                    using var access = turn?.TryJoin();
                    files = await fileSystem.CaptureFilesAsync(cancellationToken).ConfigureAwait(false);
                    await fileSystem.StopAsync(cancellationToken).ConfigureAwait(false);
                }

                return new ExecutionResult(this._stdout.ToString(), this._stderr.ToString(), output, files);
            }

            ulong maximum = options.ResourceLimits.MaxSuspensions ?? 1_000;
            if (++this._suspensions > maximum)
            {
                logger.LimitExceeded(this._executionId, nameof(MontyResourceLimits.MaxSuspensions),
                    maximum.ToString(CultureInfo.InvariantCulture), this._suspensions.ToString(CultureInfo.InvariantCulture));
                throw new InvalidOperationException($"Monty suspension limit {maximum} exceeded.");
            }

            var request = response.KindCase switch
            {
                WorkerEvent.KindOneofCase.NameLookup => new ClientRequest
                {
                    ResumeNameLookup = new ResumeNameLookup { Undefined = new Unit() },
                },
                WorkerEvent.KindOneofCase.FunctionCall => calls.Register(response.FunctionCall),
                WorkerEvent.KindOneofCase.ResolveFutures =>
                    await calls.ResolveAsync(response.ResolveFutures, toolToken, cancellationToken).ConfigureAwait(false),
                WorkerEvent.KindOneofCase.OsCall =>
                    await this.HandleOsCallAsync(response.OsCall, fileSystem, calls, cancellationToken).ConfigureAwait(false),
                _ => throw new InvalidOperationException($"Unexpected Monty protocol event: {response.KindCase}."),
            };
            frame = this.Encode(request);
        }
    }

    private byte[] Encode(ClientRequest request)
    {
        if (Activity.Current is { IdFormat: ActivityIdFormat.W3C, Id: { } traceparent })
        {
            request.Traceparent = traceparent;
        }
        if (request.CalculateSize() > options.MaxProtocolFrameBytes)
        {
            throw new InvalidOperationException($"Monty request frame exceeded the {options.MaxProtocolFrameBytes}-byte limit.");
        }
        return request.ToByteArray();
    }

    private async Task<WorkerEvent> ExchangeAsync(MontyProcess worker, byte[] frame, CancellationToken cancellationToken)
    {
        await worker.WriteAsync(frame, cancellationToken).ConfigureAwait(false);
        while (true)
        {
            var buffer = await worker.ReadAsync(cancellationToken).ConfigureAwait(false);
            var response = WorkerEvent.Parser.ParseFrom(buffer);
            MontyProtocolValidator.Validate(response);
            switch (response.KindCase)
            {
                case WorkerEvent.KindOneofCase.Print:
                    foreach (var segment in response.Print.Segments)
                    {
                        bool stderr = segment.Stream == PrintStream.Stderr;
                        var output = stderr ? this._stderr : this._stdout;
                        int remaining = options.MaxOutputCharacters - output.Length;
                        if (remaining >= 0)
                        {
                            output.Append(segment.Text, 0, Math.Min(remaining, segment.Text.Length));
                            if (segment.Text.Length > remaining)
                            {
                                output.Append(stderr ? "\n[stderr truncated]" : "\n[stdout truncated]");
                            }
                        }
                    }
                    break;
                case WorkerEvent.KindOneofCase.Error:
                    var exception = response.Error.Exception;
                    throw this.Failure("Monty code execution failed.", $"{exception.ExcType}: {exception.Message}");
                case WorkerEvent.KindOneofCase.TypingError:
                    throw this.Failure("Monty type checking failed.", response.TypingError.Diagnostics);
                case WorkerEvent.KindOneofCase.SessionRefused:
                    throw this.Failure("Monty refused the session.", response.SessionRefused.Message);
                case WorkerEvent.KindOneofCase.FatalError:
                    throw this.Failure("Monty protocol error. Check the native runtime version.", response.FatalError.Message);
                default:
                    return response;
            }
        }
    }

    private InvalidOperationException Failure(string message, string detail) =>
        new(options.IncludeDetailedErrors ? message + "\n" + detail : message);

    private async Task<ClientRequest> HandleOsCallAsync(
        OsCall call, FileSystemBridgeClient? fileSystem, MontyHostCalls calls, CancellationToken cancellationToken)
    {
        switch (call.CallCase)
        {
            case OsCall.CallOneofCase.SystemSleep:
            case OsCall.CallOneofCase.Sleep:
                var delay = this.ReserveSleep((call.SystemSleep ?? call.Sleep).Seconds);
                await Task.Delay(delay, cancellationToken).ConfigureAwait(false);
                return new ClientRequest
                {
                    ResumeCall = new ResumeCall
                    {
                        CallId = call.CallId,
                        Values = new Arena { NodeCount = 1, Nodes = { new MontyNode { None = new Unit() } } },
                        Result = new ExtFunctionResult { ReturnValue = 0 },
                    },
                };
            case OsCall.CallOneofCase.AsyncSystemSleep:
            case OsCall.CallOneofCase.AsyncSleep:
                return calls.RegisterSleep(call.CallId, this.ReserveSleep((call.AsyncSystemSleep ?? call.AsyncSleep).Delay));
            case >= OsCall.CallOneofCase.Exists and <= OsCall.CallOneofCase.Rename:
            case OsCall.CallOneofCase.Scan:
            case OsCall.CallOneofCase.CreateExclusive:
            case OsCall.CallOneofCase.WriteBytesAt:
                if (fileSystem is not null)
                {
                    using var access = turn?.TryJoin();
                    return await fileSystem.HandleAsync(call, cancellationToken).ConfigureAwait(false);
                }
                break;
        }

        return new ClientRequest
        {
            ResumeCall = new ResumeCall { CallId = call.CallId, Result = new ExtFunctionResult { NotHandled = new Unit() } },
        };
    }

    private TimeSpan ReserveSleep(double seconds)
    {
        if (!double.IsFinite(seconds) || seconds < 0 || seconds > (uint.MaxValue - 1) / 1000d)
        {
            throw new InvalidOperationException("Monty requested an invalid sleep duration.");
        }

        var duration = TimeSpan.FromSeconds(seconds);
        this._sleepUsed += duration;
        if (options.ResourceLimits.MaxTotalSleepDuration is { } limit &&
            (this._sleepUsed > limit || (limit == TimeSpan.Zero && seconds > 0)))
        {
            logger.LimitExceeded(this._executionId, nameof(MontyResourceLimits.MaxTotalSleepDuration), limit.ToString(), this._sleepUsed.ToString());
            throw new TimeoutException("Monty sleep limit exceeded.");
        }
        return duration;
    }

    private static ResourceLimits CreateResourceLimits(MontyResourceLimits limits)
    {
        var result = new ResourceLimits();
        if (limits.MaxMemoryBytes is { } maxMemory)
        {
            result.MaxMemoryBytes = maxMemory;
        }
        if (limits.GarbageCollectionInterval is { } gcInterval)
        {
            result.GcInterval = gcInterval;
        }
        if (limits.MaxRecursionDepth is { } maxRecursion)
        {
            result.MaxRecursionDepth = maxRecursion;
        }
        if (limits.MaxSuspensions is { } maxSuspensions)
        {
            result.MaxSuspensions = maxSuspensions;
        }
        if (limits.MaxFeedDuration is { } maxFeed)
        {
            result.MaxFeedDurationMicros = ToMicroseconds(maxFeed);
        }
        if (limits.MaxTurnDuration is { } maxTurn)
        {
            result.MaxTurnDurationMicros = ToMicroseconds(maxTurn);
        }
        if (limits.MaxTotalSleepDuration is { } maxSleep)
        {
            result.MaxTotalSleepMicros = ToMicroseconds(maxSleep);
        }
        return result;
    }

    private static ulong ToMicroseconds(TimeSpan duration) => (ulong)(duration.Ticks / TimeSpan.TicksPerMicrosecond);
}
