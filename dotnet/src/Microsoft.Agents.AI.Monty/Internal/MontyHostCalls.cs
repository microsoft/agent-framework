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
    ILogger logger,
    string executionId)
{
    private readonly Dictionary<string, AIFunction> _tools = tools.ToDictionary(static tool => tool.Name, StringComparer.Ordinal);
    private readonly Dictionary<uint, PendingCall> _pending = [];
    private int _invoked;

    public int Invoked => this._invoked;

    public bool HasPendingCalls => this._pending.Count != 0;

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
            return new CallResult();
        }));

    private ClientRequest RegisterError(uint id, string type, string message) =>
        this.Add(id, new PendingCall(0, _ => Task.FromResult(
            new CallResult(Error: new RaisedException { ExcType = type, Message = message }))));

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

    public async Task<ClientRequest> ResolveAsync(ResolveFutures futures, CancellationToken cancellationToken)
    {
        // Validate the entire batch before scheduling anything that can have side effects.
        var ids = futures.PendingCallIds;
        if (ids.Any(id => !this._pending.ContainsKey(id)))
        {
            throw new InvalidOperationException("Unknown Monty future call ID.");
        }

        // Resume as soon as one result is ready. Another coroutine may depend on the
        // guest acting on that result. Subsequent suspensions reuse the other tasks.
        var tasks = ids.Select(id => this._pending[id].StartAsync(cancellationToken)).ToArray();
        var completed = await Task.WhenAny(tasks).WaitAsync(cancellationToken).ConfigureAwait(false);
        uint id = ids[Array.IndexOf(tasks, completed)];
        this._pending.Remove(id);
        var result = await completed.ConfigureAwait(false);
        var response = new ResumeFutures { Values = new Arena() };
        response.Results.Add(new FutureResult
        {
            CallId = id,
            Result = result.Error is null
                ? new ExtFunctionResult { ReturnValue = MontyValueConverter.Append(response.Values, result.Value) }
                : new ExtFunctionResult { Error = result.Error },
        });
        return new ClientRequest { ResumeFutures = response };
    }

    private async Task<CallResult> InvokeAsync(
        AIFunction tool, uint id, AIFunctionArguments arguments, CancellationToken cancellationToken)
    {
        using var activity = MontyTelemetry.ActivitySource.StartActivity("monty.host_tool");
        activity?.SetTag("gen_ai.tool.name", tool.Name);
        var stopwatch = Stopwatch.StartNew();
        logger.HostToolStarting(executionId, tool.Name, id);
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            Interlocked.Increment(ref this._invoked);
            var value = await tool.InvokeAsync(arguments, cancellationToken).ConfigureAwait(false);
            cancellationToken.ThrowIfCancellationRequested();
            var json = value switch
            {
                null => default,
                JsonElement element => element,
                _ => JsonSerializer.SerializeToElement(value, AIJsonUtilities.DefaultOptions.GetTypeInfo(value.GetType())),
            };
            int bytes = json.ValueKind == JsonValueKind.Undefined ? 4 : Encoding.UTF8.GetByteCount(json.GetRawText());
            this.CheckLimit(nameof(options.MaxToolResultBytes), options.MaxToolResultBytes, bytes);
            activity?.SetStatus(ActivityStatusCode.Ok);
            logger.HostToolCompleted(executionId, tool.Name, id, stopwatch.ElapsedMilliseconds);
            return new CallResult(json);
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
            string message = options.IncludeDetailedErrors ? $"{ex.GetType().Name}: {ex.Message}" : "Host tool execution failed.";
            if (Encoding.UTF8.GetByteCount(message) > options.MaxToolResultBytes)
            {
                message = "Host tool execution failed.";
            }
            return new CallResult(Error: new RaisedException { ExcType = "RuntimeError", Message = message });
        }
    }

    private void CheckLimit(string name, int maximum, long actual)
    {
        if (actual > maximum)
        {
            logger.LimitExceeded(executionId, name, maximum.ToString(CultureInfo.InvariantCulture), actual.ToString(CultureInfo.InvariantCulture));
            throw new InvalidOperationException($"Monty exceeded the {name} limit of {maximum}.");
        }
    }

    private sealed class PendingCall(int bytes, Func<CancellationToken, Task<CallResult>> invoke)
    {
        private Task<CallResult>? _task;

        public int Bytes => bytes;

        // A tool can block synchronously before returning a task. Keep the protocol loop cancellable.
        public Task<CallResult> StartAsync(CancellationToken token) =>
            this._task ??= Task.Run(() => invoke(token), token);
    }

    private sealed record CallResult(JsonElement Value = default, RaisedException? Error = null);
}
