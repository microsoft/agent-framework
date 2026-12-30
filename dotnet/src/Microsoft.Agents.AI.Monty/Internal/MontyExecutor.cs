// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;

namespace Microsoft.Agents.AI.Monty.Internal;

#pragma warning disable CA1001 // Snapshots can outlive their provider. WaitAsync never creates a native wait handle.
internal sealed class MontyExecutor
#pragma warning restore CA1001
{
    private readonly MontyCodeActProviderOptions _options;
    private readonly MontyFileMount? _workspace;
    private readonly SemaphoreSlim _writableMountGate = new(1, 1);
    private readonly AsyncLocal<MountTurn?> _currentTurn = new();

    public MontyExecutor(MontyCodeActProviderOptions options, ILoggerFactory? loggerFactory)
    {
        this._options = options.Snapshot();
        this.Logger = loggerFactory?.CreateLogger("Microsoft.Agents.AI.Monty") ?? NullLogger.Instance;
        if (options.WorkspaceRoot is not null)
        {
            this._workspace = MontyFileMountHelper.Normalize(
                new MontyFileMount(options.WorkspaceRoot, "/input", MontyFileMountMode.ReadWrite, captureWrites: true));
        }
    }

    public ILogger Logger { get; }

    public MontyCodeActApprovalMode ApprovalMode => this._options.ApprovalMode;

    public Func<AIFunction, bool>? UseFullToolSchema => this._options.UseFullToolSchema;

    internal sealed record RunSnapshot(IReadOnlyList<AIFunction> Tools, IReadOnlyList<MontyFileMount> FileMounts);

    public RunSnapshot CreateSnapshot(
        Dictionary<string, AIFunction> tools,
        OrderedDictionary<string, MontyFileMount> mounts)
    {
        MontyFileMount[] effective = this._workspace is not null && !mounts.ContainsKey(this._workspace.MountPath)
            ? [this._workspace, .. mounts.Values]
            : [.. mounts.Values];
        if (OperatingSystem.IsMacOS())
        {
            MontyFileMountHelper.ValidateHostMountBoundaries(effective);
        }
        return new([.. tools.Values], effective);
    }

    public async Task<List<AIContent>> ExecuteAsync(
        RunSnapshot snapshot,
        string code,
        bool approvalRequired,
        CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        deadline.CancelAfter(this._options.RequestTimeout);
        MountTurn? turn = null;
        if (snapshot.FileMounts.Any(static mount => mount.Mode == MontyFileMountMode.ReadWrite))
        {
            turn = this._currentTurn.Value?.TryJoin();
            if (turn is null)
            {
                try
                {
                    await this._writableMountGate.WaitAsync(deadline.Token).ConfigureAwait(false);
                }
                catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
                {
                    throw new TimeoutException("Monty exceeded the parent timeout waiting for the writable workspace.");
                }
                turn = new MountTurn(this._writableMountGate);
            }
            this._currentTurn.Value = turn;
        }

        using (turn)
        {
            var client = new MontyProtocolClient(this._options, snapshot, approvalRequired, this.Logger, turn);
            return BuildContents(await client.RunAsync(code, deadline.Token, cancellationToken).ConfigureAwait(false));
        }
    }

    private static List<AIContent> BuildContents(MontyProtocolClient.ExecutionResult result)
    {
        var contents = new List<AIContent>();

        if (!string.IsNullOrEmpty(result.Stdout))
        {
            contents.Add(new TextContent(result.Stdout));
        }

        if (!string.IsNullOrEmpty(result.Stderr))
        {
            contents.Add(new TextContent("stderr:\n" + result.Stderr));
        }

        if (result.Output.ValueKind != JsonValueKind.Null)
        {
            contents.Add(new TextContent("result:\n" + result.Output.GetRawText()));
        }
        if (contents.Count == 0)
        {
            contents.Add(new TextContent("Code executed successfully without output."));
        }
        contents.AddRange(result.CapturedFiles);
        return contents;
    }

    // Each nested execution gets its own turn. An inherited context may have one child
    // (or one in-flight filesystem operation), never two simultaneous writers.
    internal sealed class MountTurn(SemaphoreSlim gate, MountTurn? parent = null) : IDisposable
    {
        private MountTurn? Parent { get; } = parent;
        private bool _busy;
        private bool _left;

        public MountTurn? TryJoin()
        {
            lock (gate)
            {
                if (this._left)
                {
                    return null;
                }
                if (this._busy)
                {
                    throw new InvalidOperationException("Concurrent nested access to a writable Monty workspace is not supported.");
                }
                this._busy = true;
                return new MountTurn(gate, this);
            }
        }

        public void Dispose()
        {
            lock (gate)
            {
                if (this._left)
                {
                    return;
                }
                this._left = true;
                // A cancelled parent can finish before its child. Keep the root gate
                // until the last active descendant has finished using the workspace.
                var current = this;
                while (current._left && !current._busy)
                {
                    if (current.Parent is null)
                    {
                        gate.Release();
                        return;
                    }
                    current = current.Parent;
                    current._busy = false;
                }
            }
        }
    }
}
