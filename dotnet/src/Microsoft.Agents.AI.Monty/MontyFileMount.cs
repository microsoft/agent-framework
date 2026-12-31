// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using Microsoft.Agents.AI.Monty.Internal;

namespace Microsoft.Agents.AI.Monty;

/// <summary>
/// Configures a host or memory-backed filesystem mount for Monty code.
/// </summary>
public sealed class MontyFileMount
{
    /// <summary>
    /// Initializes a host-directory mount.
    /// </summary>
    /// <param name="hostPath">The host directory opened by the Rust <c>monty-fs</c> bridge.</param>
    /// <param name="mountPath">The absolute virtual path visible to Monty code.</param>
    /// <param name="mode">The mount access mode. <see cref="MontyFileMountMode.Memory"/> is invalid here.</param>
    /// <param name="writeBytesLimit">Optional cumulative write limit.</param>
    /// <param name="memoryUsageLimit">Memory budget for overlay data and transient results.</param>
    /// <param name="captureWrites">Whether created or modified files are returned as <c>DataContent</c>.</param>
    public MontyFileMount(
        string hostPath,
        string mountPath,
        MontyFileMountMode mode = MontyFileMountMode.ReadOnly,
        ulong? writeBytesLimit = null,
        ulong memoryUsageLimit = 16UL * 1024 * 1024,
        bool captureWrites = false)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(hostPath);
        if (!Enum.IsDefined(mode))
        {
            throw new ArgumentOutOfRangeException(nameof(mode));
        }
        if (mode == MontyFileMountMode.Memory)
        {
            throw new ArgumentException("Use CreateMemory for a memory mount.", nameof(mode));
        }
        this.HostPath = hostPath;
        this.MountPath = MontyFileMountHelper.NormalizeMountPath(mountPath);
        this.Mode = mode;
        this.WriteBytesLimit = writeBytesLimit;
        this.MemoryUsageLimit = ValidateMemoryLimit(memoryUsageLimit);
        this.CaptureWrites = captureWrites;
        this.InitialFiles = [];
    }

    private MontyFileMount(
        string mountPath,
        IReadOnlyList<MontyFile> initialFiles,
        ulong? writeBytesLimit,
        ulong memoryUsageLimit,
        bool captureWrites)
    {
        this.MountPath = MontyFileMountHelper.NormalizeMountPath(mountPath);
        this.Mode = MontyFileMountMode.Memory;
        this.InitialFiles = initialFiles;
        this.WriteBytesLimit = writeBytesLimit;
        this.MemoryUsageLimit = ValidateMemoryLimit(memoryUsageLimit);
        this.CaptureWrites = captureWrites;
    }

    /// <summary>
    /// Gets the host directory for host-backed mounts, or <see langword="null"/> for memory mounts.
    /// </summary>
    public string? HostPath { get; }

    /// <summary>
    /// Gets the virtual mount path visible to Monty code.
    /// </summary>
    public string MountPath { get; }

    /// <summary>
    /// Gets the mount access mode.
    /// </summary>
    public MontyFileMountMode Mode { get; }

    /// <summary>
    /// Gets initial files for a memory mount.
    /// </summary>
    public IReadOnlyList<MontyFile> InitialFiles { get; }

    /// <summary>
    /// Gets the optional cumulative write limit.
    /// </summary>
    public ulong? WriteBytesLimit { get; }

    /// <summary>
    /// Gets the memory budget for overlay data and transient results.
    /// </summary>
    public ulong MemoryUsageLimit { get; }

    /// <summary>
    /// Gets whether files written through this mount are returned as output.
    /// </summary>
    public bool CaptureWrites { get; }

    /// <summary>
    /// Creates a private memory-overlay mount.
    /// </summary>
    /// <param name="mountPath">The absolute virtual path visible to Monty code.</param>
    /// <param name="initialFiles">Optional initial files.</param>
    /// <param name="writeBytesLimit">Optional cumulative write limit.</param>
    /// <param name="memoryUsageLimit">Memory budget for retained files and transient results.</param>
    /// <param name="captureWrites">Whether created or modified files are returned as <c>DataContent</c>.</param>
    public static MontyFileMount CreateMemory(
        string mountPath,
        IEnumerable<MontyFile>? initialFiles = null,
        ulong? writeBytesLimit = null,
        ulong memoryUsageLimit = 16UL * 1024 * 1024,
        bool captureWrites = true)
    {
        var files = initialFiles?.ToList() ?? [];
        foreach (var file in files)
        {
            ArgumentNullException.ThrowIfNull(file, nameof(initialFiles));
        }
        return new(mountPath, files.AsReadOnly(), writeBytesLimit, memoryUsageLimit, captureWrites);
    }

    private static ulong ValidateMemoryLimit(ulong memoryUsageLimit) =>
        memoryUsageLimit > 0 ? memoryUsageLimit : throw new ArgumentException("MemoryUsageLimit must be positive.", nameof(memoryUsageLimit));
}
