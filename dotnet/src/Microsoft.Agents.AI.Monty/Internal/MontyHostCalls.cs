// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.Linq;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Monty.V1;

namespace Microsoft.Agents.AI.Monty.Internal;

/// <summary>Per-execution host futures. Registering a future never starts a tool.</summary>
internal sealed class MontyHostCalls(
    MontyCodeActProviderOptions options,
    IReadOnlyList<AIFunction> tools,
    bool approvalRequired,
    ILogger logger,
    string executionId)
{
    private const string ToolFailureMessage = "Host tool execution failed.";
    private readonly Dictionary<string, AIFunction> _tools = tools.ToDictionary(static tool => tool.Name, StringComparer.Ordinal);
    private readonly Dictionary<uint, PendingCall> _pending = [];
    private int _invoked;

    public int Invoked => this._invoked;

    public bool HasPendingCalls => this._pending.Count != 0;

    public void ValidateApproval()
    {
        // The snapshot fixes tool identities, but a tool can change the services it exposes.
        if (!approvalRequired && MontyCodeActProvider.ComputeApprovalRequired(options.ApprovalMode, this._tools.Values))
        {
            throw new InvalidOperationException(
                "A Monty tool now requires approval. Start a new agent run or recreate the standalone function.");
        }
    }

    public ClientRequest Register(FunctionCall call)
    {
        int bytes = call.CalculateSize();
        this.CheckLimit(nameof(options.MaxToolArgumentsBytes), options.MaxToolArgumentsBytes, bytes);

        string name = call.FunctionName;
        if (string.Equals(name, "call_tool", StringComparison.Ordinal))
        {
            if (call.Args.Count != 1 || call.Values.Nodes[(int)call.Args[0]].KindCase != MontyNode.KindOneofCase.Str
                || string.IsNullOrWhiteSpace(call.Values.Nodes[(int)call.Args[0]].Str))
            {
                return this.RegisterError(call.CallId, "ValueError", "call_tool requires one nonempty positional tool name.");
            }
            name = MontyValueConverter.DecodeString(call.Values, call.Args[0]);
        }
        else if (call.Args.Count != 0)
        {
            return this.RegisterError(call.CallId, "TypeError", "Host tool parameters must be passed as keyword arguments.");
        }

        if (!this._tools.TryGetValue(name, out var tool))
        {
            return this.RegisterError(call.CallId, "ValueError", "Host tool is not registered.");
        }

        var arguments = MontyValueConverter.DecodeArguments(call, options.MaxToolArgumentsBytes, out int expandedBytes);
        uint id = call.CallId;
        return this.Add(id, new PendingCall(Math.Max(bytes, expandedBytes),
            token => this.InvokeAsync(tool, id, arguments, token)));
    }

    public ClientRequest RegisterSleep(uint id, TimeSpan delay) =>
        this.Add(id, new PendingCall(0, async token =>
        {
            await Task.Delay(delay, token).ConfigureAwait(false);
            return Response(id);
        }));

    private ClientRequest RegisterError(uint id, string type, string message) =>
        this.Add(id, new PendingCall(0, _ => Task.FromResult(this.Error(id, type, message))));

    private ClientRequest Add(uint id, PendingCall call)
    {
        this.CheckLimit(nameof(options.MaxConcurrentToolCalls), options.MaxConcurrentToolCalls, this._pending.Count + 1);
        this.CheckLimit("pending argument bytes", options.MaxProtocolFrameBytes,
            this._pending.Values.Sum(static other => (long)other.Bytes) + call.Bytes);
        if (!this._pending.TryAdd(id, call))
        {
            throw new InvalidOperationException("Duplicate Monty call ID.");
        }
        return new ClientRequest
        {
            ResumeCall = new ResumeCall { CallId = id, Result = new ExtFunctionResult { Future = id } },
        };
    }

    public async Task<ClientRequest> ResolveAsync(ResolveFutures futures, CancellationToken toolToken, CancellationToken cancellationToken)
    {
        // Validate the entire batch before scheduling anything that can have side effects.
        var ids = futures.PendingCallIds;
        if (ids.Any(id => !this._pending.ContainsKey(id)))
        {
            throw new InvalidOperationException("Unknown Monty future call ID.");
        }

        // Resume as soon as one result is ready. Another coroutine may depend on the
        // guest acting on that result. Subsequent suspensions reuse the other tasks.
        var tasks = ids.Select(id => this._pending[id].StartAsync(toolToken, cancellationToken)).ToArray();
        var completed = await Task.WhenAny(tasks).WaitAsync(cancellationToken).ConfigureAwait(false);
        uint id = ids[Array.IndexOf(tasks, completed)];
        this._pending.Remove(id);
        return await completed.ConfigureAwait(false);
    }

    private ClientRequest Error(uint id, string type, string message)
    {
        if (message.Length > options.MaxToolResultBytes || Encoding.UTF8.GetByteCount(message) > options.MaxToolResultBytes)
        {
            message = ToolFailureMessage[..Math.Min(options.MaxToolResultBytes, ToolFailureMessage.Length)];
        }
        return Response(id, error: new RaisedException { ExcType = type, Message = message });
    }

    private static ClientRequest Response(uint id, JsonElement value = default, RaisedException? error = null)
    {
        var response = new ResumeFutures { Values = new Arena() };
        response.Results.Add(new FutureResult
        {
            CallId = id,
            Result = error is null
                ? new ExtFunctionResult { ReturnValue = MontyValueConverter.Append(response.Values, value) }
                : new ExtFunctionResult { Error = error },
        });
        return new ClientRequest { ResumeFutures = response };
    }

    private async Task<ClientRequest> InvokeAsync(
        AIFunction tool, uint id, AIFunctionArguments arguments, CancellationToken cancellationToken)
    {
        // Recheck at dispatch, outside the guest-catchable tool exception handler.
        this.ValidateApproval();
        using var activity = MontyTelemetry.ActivitySource.StartActivity("monty.host_tool");
        activity?.SetTag("gen_ai.tool.name", tool.Name);
        var stopwatch = Stopwatch.StartNew();
        logger.HostToolStarting(executionId, tool.Name, id);
        object? value;
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            Interlocked.Increment(ref this._invoked);
            value = await tool.InvokeAsync(arguments, cancellationToken).ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            throw;
        }
        catch (System.Exception ex)
        {
            // Redact here, before sandbox code can catch and print the error. Logs never opt in.
            MontyTelemetry.RecordError(activity, ex);
            logger.HostToolFailed(executionId, tool.Name, id, ex.GetType().Name);
            string message = options.IncludeDetailedErrors && ex.Message.Length <= options.MaxToolResultBytes
                ? $"{ex.GetType().Name}: {ex.Message}" : ToolFailureMessage;
            return this.Error(id, "RuntimeError", message);
        }

        // Guest code can catch invocation errors, but not host result policy failures.
        cancellationToken.ThrowIfCancellationRequested();
        ClientRequest? result;
        long bytes;
        try
        {
            result = MontyValueConverter.TryGetHostResult(value, options.MaxToolResultBytes, out var json, out bytes)
                ? Response(id, json) : null;
        }
        catch (System.Exception ex)
        {
            MontyTelemetry.RecordError(activity, ex);
            logger.HostToolFailed(executionId, tool.Name, id, ex.GetType().Name);
            if (!options.IncludeDetailedErrors && value is not JsonElement)
            {
                throw new InvalidOperationException("Monty could not convert the host tool result.");
            }
            throw;
        }

        if (result is null)
        {
            var error = this.LimitExceeded(nameof(options.MaxToolResultBytes), options.MaxToolResultBytes, bytes);
            MontyTelemetry.RecordError(activity, error);
            throw error;
        }
        activity?.SetStatus(ActivityStatusCode.Ok);
        logger.HostToolCompleted(executionId, tool.Name, id, stopwatch.ElapsedMilliseconds);
        return result;
    }

    private void CheckLimit(string name, int maximum, long actual)
    {
        if (actual > maximum)
        {
            throw this.LimitExceeded(name, maximum, actual);
        }
    }

    private InvalidOperationException LimitExceeded(string name, int maximum, long actual)
    {
        logger.LimitExceeded(executionId, name, maximum.ToString(CultureInfo.InvariantCulture), actual.ToString(CultureInfo.InvariantCulture));
        return new InvalidOperationException($"Monty exceeded the {name} limit of {maximum}.");
    }

    private sealed class PendingCall(int bytes, Func<CancellationToken, Task<ClientRequest>> invoke)
    {
        private Task<ClientRequest>? _task;

        public int Bytes => bytes;

        // A tool can block synchronously before returning a task. Keep the protocol loop cancellable.
        public Task<ClientRequest> StartAsync(CancellationToken toolToken, CancellationToken cancellationToken)
        {
            cancellationToken.ThrowIfCancellationRequested();
            return this._task ??= Task.Run(() => invoke(toolToken), cancellationToken);
        }
    }
}
