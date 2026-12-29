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

    public MontyExecutor(MontyCodeActProviderOptions options)
    {
        this._options = options.Snapshot();
        this.Logger = options.LoggerFactory?.CreateLogger("Microsoft.Agents.AI.Monty") ?? NullLogger.Instance;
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
        OrderedDictionary<string, MontyFileMount> mounts) =>
        new([.. tools.Values], this._workspace is not null && !mounts.ContainsKey(this._workspace.MountPath)
            ? [this._workspace, .. mounts.Values]
            : [.. mounts.Values]);

    public async Task<List<AIContent>> ExecuteAsync(
        RunSnapshot snapshot,
        string code,
        CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var client = new MontyProtocolClient(this._options, snapshot, this.Logger);
        if (!snapshot.FileMounts.Any(static mount => mount.Mode == MontyFileMountMode.ReadWrite))
        {
            return BuildContents(await client.RunAsync(code, cancellationToken).ConfigureAwait(false));
        }

        // A host tool can invoke this provider again. Join its active turn, but never a stale
        // execution context copied before the last participant left.
        var turn = this._currentTurn.Value;
        if (turn?.TryJoin() is not true)
        {
            if (!await this._writableMountGate.WaitAsync(TimeSpan.FromMinutes(10), cancellationToken).ConfigureAwait(false))
            {
                throw new TimeoutException("Timed out waiting for the Monty writable workspace.");
            }

            this._currentTurn.Value = turn = new MountTurn();
        }

        try
        {
            return BuildContents(await client.RunAsync(code, cancellationToken).ConfigureAwait(false));
        }
        finally
        {
            if (turn.Leave())
            {
                this._writableMountGate.Release();
            }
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

    private sealed class MountTurn
    {
        private readonly Lock _lock = new();
        private int _participants = 1;

        public bool TryJoin()
        {
            lock (this._lock)
            {
                if (this._participants == 0)
                {
                    return false;
                }

                this._participants++;
                return true;
            }
        }

        public bool Leave()
        {
            lock (this._lock)
            {
                return --this._participants == 0;
            }
        }
    }
}
