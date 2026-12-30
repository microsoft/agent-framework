// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Monty.Internal;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Monty;

/// <summary>
/// An <see cref="AIContextProvider"/> that injects a Monty-backed <c>execute_code</c>
/// tool into an agent.
/// </summary>
/// <remarks>
/// Generated Python runs in a crash-isolated Monty worker process with no ambient filesystem,
/// network, environment, or subprocess access. Only tools explicitly registered on this provider
/// are available to generated code.
/// </remarks>
public sealed class MontyCodeActProvider : AIContextProvider, IDisposable
{
    internal const string FixedStateKey = "MontyCodeActProvider";

    private static readonly IReadOnlyList<string> s_stateKeys = [FixedStateKey];

    private readonly MontyExecutor _executor;
    private readonly Lock _registryLock = new();
    private readonly Dictionary<string, AIFunction> _tools;
    private readonly OrderedDictionary<string, MontyFileMount> _fileMounts;
    private volatile bool _disposed;

    /// <summary>
    /// Initializes a new instance of the <see cref="MontyCodeActProvider"/> class.
    /// </summary>
    /// <param name="options">Optional provider configuration.</param>
    /// <param name="loggerFactory">Optional logger factory for Monty lifecycle and security-boundary events.</param>
    public MontyCodeActProvider(MontyCodeActProviderOptions? options = null, ILoggerFactory? loggerFactory = null)
    {
        options ??= new MontyCodeActProviderOptions();
        this._executor = new MontyExecutor(options, loggerFactory);
        this._tools = CollectTools(options.Tools);
        this._fileMounts = CollectMounts(options.FileMounts);
    }

    /// <inheritdoc/>
    public override IReadOnlyList<string> StateKeys => s_stateKeys;

    /// <summary>
    /// Adds tools to the provider-owned registry. Duplicate names replace existing registrations.
    /// Tools named <c>execute_code</c> are excluded to prevent nested registration.
    /// </summary>
    /// <param name="tools">The tools to add.</param>
    public void AddTools(params AIFunction[] tools)
    {
        _ = Throw.IfNull(tools);
        this.ThrowIfDisposed();

        var additions = CollectTools(tools);
        lock (this._registryLock)
        {
            foreach (var (name, tool) in additions)
            {
                this._tools[name] = tool;
            }
        }
    }

    /// <summary>
    /// Returns the currently registered tools.
    /// </summary>
    public IReadOnlyList<AIFunction> GetTools()
    {
        lock (this._registryLock)
        {
            return this._tools.Values.ToList();
        }
    }

    /// <summary>
    /// Removes tools by name.
    /// </summary>
    /// <param name="names">The names to remove.</param>
    public void RemoveTools(params string[] names)
    {
        _ = Throw.IfNull(names);
        this.ThrowIfDisposed();

        foreach (var name in names)
        {
            ArgumentException.ThrowIfNullOrWhiteSpace(name, nameof(names));
        }
        lock (this._registryLock)
        {
            foreach (var name in names)
            {
                _ = this._tools.Remove(name);
            }
        }
    }

    /// <summary>
    /// Removes all registered tools.
    /// </summary>
    public void ClearTools()
    {
        this.ThrowIfDisposed();
        lock (this._registryLock)
        {
            this._tools.Clear();
        }
    }

    /// <summary>
    /// Adds filesystem mounts. Duplicate virtual paths replace existing registrations.
    /// </summary>
    /// <param name="mounts">The mounts to add.</param>
    public void AddFileMounts(params MontyFileMount[] mounts)
    {
        _ = Throw.IfNull(mounts);
        this.ThrowIfDisposed();

        var additions = CollectMounts(mounts);
        lock (this._registryLock)
        {
            foreach (var (path, mount) in additions)
            {
                this._fileMounts[path] = mount;
            }
        }
    }

    /// <summary>
    /// Returns the currently registered filesystem mounts.
    /// </summary>
    public IReadOnlyList<MontyFileMount> GetFileMounts()
    {
        lock (this._registryLock)
        {
            return this._fileMounts.Values.ToList();
        }
    }

    /// <summary>
    /// Removes filesystem mounts by virtual path.
    /// </summary>
    /// <param name="mountPaths">The virtual paths to remove.</param>
    public void RemoveFileMounts(params string[] mountPaths)
    {
        _ = Throw.IfNull(mountPaths);
        this.ThrowIfDisposed();

        var normalized = Array.ConvertAll(mountPaths, MontyFileMountHelper.NormalizeMountPath);
        lock (this._registryLock)
        {
            foreach (var mountPath in normalized)
            {
                _ = this._fileMounts.Remove(mountPath);
            }
        }
    }

    /// <summary>
    /// Removes all filesystem mounts.
    /// </summary>
    public void ClearFileMounts()
    {
        this.ThrowIfDisposed();
        lock (this._registryLock)
        {
            this._fileMounts.Clear();
        }
    }

    /// <inheritdoc/>
    protected override ValueTask<AIContext> ProvideAIContextAsync(
        InvokingContext context,
        CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(context);
        this.ThrowIfDisposed();

        MontyExecutor.RunSnapshot snapshot;
        lock (this._registryLock)
        {
            snapshot = this._executor.CreateSnapshot(this._tools, this._fileMounts);
        }

        FeatureUsageMarker.MarkUsed();
        AIFunction executeCode = new MontyExecuteCodeFunction(this._executor, snapshot);
        return new ValueTask<AIContext>(new AIContext
        {
            Instructions = InstructionBuilder.BuildContextInstructions(),
            Tools = [executeCode.GetService<ApprovalRequiredAIFunction>() ?? executeCode],
        });
    }

    internal static Dictionary<string, AIFunction> CollectTools(IEnumerable<AIFunction>? tools)
    {
        var result = new Dictionary<string, AIFunction>(StringComparer.Ordinal);
        foreach (var tool in tools ?? [])
        {
            ArgumentNullException.ThrowIfNull(tool, nameof(tools));
            if (!string.Equals(tool.Name, MontyExecuteCodeFunction.ExecuteCodeName, StringComparison.Ordinal))
            {
                result[tool.Name] = tool;
            }
        }

        return result;
    }

    internal static OrderedDictionary<string, MontyFileMount> CollectMounts(IEnumerable<MontyFileMount>? mounts)
    {
        var result = new OrderedDictionary<string, MontyFileMount>(StringComparer.Ordinal);
        foreach (var mount in mounts ?? [])
        {
            var normalized = MontyFileMountHelper.Normalize(mount);
            result[normalized.MountPath] = normalized;
        }

        return result;
    }

    internal static bool ComputeApprovalRequired(
        MontyCodeActApprovalMode mode,
        IEnumerable<AIFunction> tools) =>
        mode == MontyCodeActApprovalMode.AlwaysRequire
            || tools.Any(static tool => tool.GetService<ApprovalRequiredAIFunction>() is not null);

    private void ThrowIfDisposed() => ObjectDisposedException.ThrowIf(this._disposed, this);

    /// <inheritdoc/>
    public void Dispose()
    {
        this._disposed = true;
    }
}
