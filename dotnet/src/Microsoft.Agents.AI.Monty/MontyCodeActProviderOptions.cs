// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using Microsoft.Agents.AI.Monty.Internal;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Monty;

/// <summary>
/// Configuration options for <see cref="MontyCodeActProvider"/> and
/// <see cref="MontyExecuteCodeFunction"/>.
/// </summary>
public sealed class MontyCodeActProviderOptions
{
    /// <summary>
    /// Gets or sets an optional explicit Monty runtime executable path.
    /// </summary>
    /// <remarks>
    /// When omitted, the provider checks <c>MONTY_EXECUTABLE_PATH</c>, then the application
    /// output and its <c>native</c> directory. <c>PATH</c> lookup is intentionally disabled.
    /// Explicit and environment-provided paths must be absolute.
    /// </remarks>
    public string? MontyExecutablePath { get; set; }

    /// <summary>
    /// Gets or sets an optional explicit Rust <c>monty-fs</c> bridge executable path.
    /// </summary>
    /// <remarks>
    /// When mounts are configured and this value is omitted, the provider checks
    /// <c>MONTY_FS_BRIDGE_PATH</c>, then the application output and its <c>native</c> directory.
    /// <c>PATH</c> lookup is intentionally disabled.
    /// </remarks>
    public string? FileSystemBridgeExecutablePath { get; set; }

    /// <summary>
    /// Gets or sets the initial host tools available to sandboxed code.
    /// </summary>
    public IEnumerable<AIFunction>? Tools { get; set; }

    /// <summary>
    /// Gets or sets a selector for tools whose full JSON schema should appear in the description.
    /// By default, simple schemas are shown as compact signatures and complex schemas in full.
    /// </summary>
    public Func<AIFunction, bool>? UseFullToolSchema { get; set; }

    /// <summary>
    /// Gets or sets the initial filesystem mounts.
    /// </summary>
    public IEnumerable<MontyFileMount>? FileMounts { get; set; }

    /// <summary>
    /// Gets or sets a dedicated host directory to expose read-write at <c>/input</c>.
    /// An explicit mount at <c>/input</c> takes precedence.
    /// </summary>
    /// <remarks>
    /// Writes persist on the host and changed files can be returned to the model.
    /// A host tool that ignores cancellation can still write here during the next execution.
    /// Never point this at an application, configuration, or shared user directory.
    /// </remarks>
    public string? WorkspaceRoot { get; set; }

    /// <summary>
    /// Gets or sets approval behavior for <c>execute_code</c>.
    /// </summary>
    /// <remarks>
    /// <see cref="MontyCodeActApprovalMode.AlwaysRequire"/> always requires approval.
    /// Under <see cref="MontyCodeActApprovalMode.NeverRequire"/>, approval is still elevated when
    /// any provider-owned tool is an <see cref="ApprovalRequiredAIFunction"/>.
    /// </remarks>
    public MontyCodeActApprovalMode ApprovalMode { get; set; } = MontyCodeActApprovalMode.NeverRequire;

    /// <summary>
    /// Gets or sets whether host exception details are exposed to generated code and execution
    /// diagnostics are returned to the caller. Defaults to <see langword="false"/>.
    /// </summary>
    /// <remarks>
    /// Use only with trusted code and a trusted caller. Code can catch, print, or return a host
    /// exception. Diagnostics can contain secrets. This setting does not enable payload logging.
    /// </remarks>
    public bool IncludeDetailedErrors { get; set; }

    /// <summary>
    /// Gets or sets the interpreter resource limits.
    /// </summary>
    public MontyResourceLimits ResourceLimits { get; set; } = new();

    /// <summary>
    /// Gets or sets whether to skip Monty's <c>ty</c>-based validation before code execution.
    /// Defaults to <see langword="false"/>, so type checking runs by default.
    /// </summary>
    public bool TypeCheckingDisabled { get; set; }

    /// <summary>
    /// Gets or sets the parent-side execution timeout.
    /// </summary>
    /// <remarks>
    /// This timeout kills the Monty worker if the complete protocol exchange takes too long,
    /// including time spent waiting for writable workspace access and host tools.
    /// A timeout or cancellation cannot forcibly stop .NET host tools. The provider can release
    /// the workspace while a tool is still running. Ensure tools honor cancellation and use
    /// separate writable workspaces for unrelated callers.
    /// </remarks>
    public TimeSpan RequestTimeout { get; set; } = TimeSpan.FromSeconds(30);

    /// <summary>
    /// Gets or sets the maximum number of captured characters per stdout and stderr stream.
    /// </summary>
    public int MaxOutputCharacters { get; set; } = 8_192;

    /// <summary>
    /// Gets or sets the maximum UTF-8 byte length of generated source.
    /// </summary>
    public int MaxCodeBytes { get; set; } = 256 * 1024;

    /// <summary>
    /// Gets or sets the maximum Monty protocol frame size.
    /// </summary>
    public int MaxProtocolFrameBytes { get; set; } = 2 * 1024 * 1024;

    /// <summary>
    /// Gets or sets the maximum encoded argument size for one host-tool call.
    /// </summary>
    public int MaxToolArgumentsBytes { get; set; } = 1024 * 1024;

    /// <summary>
    /// Gets or sets the maximum serialized result size for one host-tool call.
    /// </summary>
    public int MaxToolResultBytes { get; set; } = 1024 * 1024;

    /// <summary>
    /// Gets or sets the maximum serialized final-expression result size.
    /// </summary>
    public int MaxResultBytes { get; set; } = 1024 * 1024;

    /// <summary>
    /// Gets or sets the maximum number of pending host calls, including asynchronous sleeps.
    /// </summary>
    public int MaxConcurrentToolCalls { get; set; } = 16;

    /// <summary>Gets or sets the maximum number of files returned by one execution.</summary>
    public int MaxCapturedFiles { get; set; } = 20;

    /// <summary>
    /// Gets or sets the maximum size of one captured file.
    /// </summary>
    public int MaxCapturedFileBytes { get; set; } = 512 * 1024;

    /// <summary>
    /// Gets or sets the maximum total size of captured files.
    /// </summary>
    public int MaxTotalCapturedFileBytes { get; set; } = 1024 * 1024;

    /// <summary>
    /// Gets or sets the only environment variables passed to Monty child processes.
    /// The parent environment is not inherited.
    /// </summary>
    public IReadOnlyDictionary<string, string>? WorkerEnvironment { get; set; }

    /// <summary>
    /// Gets or sets the working directory used to start the Monty worker.
    /// </summary>
    public string? WorkingDirectory { get; set; }

    internal MontyCodeActProviderOptions Snapshot()
    {
        ArgumentNullException.ThrowIfNull(this.ResourceLimits);
        ArgumentOutOfRangeException.ThrowIfLessThan(this.RequestTimeout, TimeSpan.FromMilliseconds(1));
        ArgumentOutOfRangeException.ThrowIfGreaterThan(this.RequestTimeout, TimeSpan.FromMilliseconds(uint.MaxValue - 1));
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(this.MaxOutputCharacters);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(this.MaxCodeBytes);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(this.MaxProtocolFrameBytes);
        ArgumentOutOfRangeException.ThrowIfGreaterThan(this.MaxProtocolFrameBytes, 256 * 1024 * 1024);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(this.MaxToolArgumentsBytes);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(this.MaxToolResultBytes);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(this.MaxResultBytes);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(this.MaxConcurrentToolCalls);
        ArgumentOutOfRangeException.ThrowIfGreaterThan(this.MaxConcurrentToolCalls, MontyProtocolValidator.MaxPendingFutures);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(this.MaxCapturedFiles);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(this.MaxCapturedFileBytes);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(this.MaxTotalCapturedFileBytes);
        if (!Enum.IsDefined(this.ApprovalMode))
        {
            throw new ArgumentOutOfRangeException(nameof(this.ApprovalMode));
        }

        var snapshot = (MontyCodeActProviderOptions)this.MemberwiseClone();
        snapshot.ResourceLimits = this.ResourceLimits.Snapshot();
        snapshot.WorkerEnvironment = this.WorkerEnvironment is null ? null : new Dictionary<string, string>(this.WorkerEnvironment);
        // Registration and removal are independent of the fixed execution policy.
        snapshot.Tools = null;
        snapshot.FileMounts = null;
        return snapshot;
    }
}
