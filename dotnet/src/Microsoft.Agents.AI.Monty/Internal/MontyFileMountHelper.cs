// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;

namespace Microsoft.Agents.AI.Monty.Internal;

internal static class MontyFileMountHelper
{
    public static MontyFileMount Normalize(MontyFileMount mount)
    {
        ArgumentNullException.ThrowIfNull(mount);

        if (!Enum.IsDefined(mount.Mode))
        {
            throw new ArgumentOutOfRangeException(nameof(mount), "Unknown Monty mount mode.");
        }

        var mountPath = NormalizeMountPath(mount.MountPath);
        if (mount.MemoryUsageLimit == 0)
        {
            throw new ArgumentException("MemoryUsageLimit must be positive.", nameof(mount));
        }

        if (mount.Mode == MontyFileMountMode.Memory)
        {
            if (mount.HostPath is not null)
            {
                throw new ArgumentException("Memory mounts must not specify HostPath.", nameof(mount));
            }

            var files = new List<MontyFile>();
            var paths = new HashSet<string>(StringComparer.Ordinal);
            ulong totalBytes = 0;
            foreach (var file in mount.InitialFiles)
            {
                var relativePath = NormalizeRelativePath(file.Path);
                if (!paths.Add(relativePath))
                {
                    throw new ArgumentException(
                        $"Duplicate initial file path '{relativePath}'.",
                        nameof(mount));
                }

                totalBytes = checked(totalBytes + (ulong)file.Data.Length);
                files.Add(new MontyFile(relativePath, file.Data, file.MediaType));
            }

            if (totalBytes > mount.MemoryUsageLimit)
            {
                throw new ArgumentException(
                    "Initial memory-mount files exceed MemoryUsageLimit.",
                    nameof(mount));
            }

            return MontyFileMount.CreateMemory(
                mountPath,
                files,
                mount.WriteBytesLimit,
                mount.MemoryUsageLimit,
                mount.CaptureWrites);
        }

        if (string.IsNullOrWhiteSpace(mount.HostPath))
        {
            throw new ArgumentException("HostPath is required for host-backed mounts.", nameof(mount));
        }
        if (OperatingSystem.IsWindows())
        {
            throw new PlatformNotSupportedException(
                "Host-directory Monty mounts are disabled on Windows. Use a memory mount instead.");
        }

        var hostPath = Path.GetFullPath(mount.HostPath);
        if (!Directory.Exists(hostPath))
        {
            throw new DirectoryNotFoundException($"Monty mount host path '{hostPath}' does not exist.");
        }

        return new MontyFileMount(
            hostPath,
            mountPath,
            mount.Mode,
            mount.WriteBytesLimit,
            mount.MemoryUsageLimit,
            mount.CaptureWrites);
    }

    public static string NormalizeMountPath(string mountPath)
    {
        if (string.IsNullOrWhiteSpace(mountPath))
        {
            throw new ArgumentException("Mount path must not be empty.", nameof(mountPath));
        }

        var normalized = mountPath.Replace('\\', '/');
        if (!normalized.StartsWith("/", StringComparison.Ordinal))
        {
            throw new ArgumentException("Mount path must be absolute.", nameof(mountPath));
        }

        var parts = normalized.Split('/', StringSplitOptions.RemoveEmptyEntries);
        if (parts.Any(static part => part is "." or ".." || part.Contains('\0')))
        {
            throw new ArgumentException(
                "Mount path must contain only normal path segments.",
                nameof(mountPath));
        }

        return parts.Length == 0 ? "/" : "/" + string.Join("/", parts);
    }

    public static string NormalizeRelativePath(string path)
    {
        if (string.IsNullOrWhiteSpace(path))
        {
            throw new ArgumentException("File path must not be empty.", nameof(path));
        }

        var normalized = path.Replace('\\', '/');
        if (normalized.StartsWith("/", StringComparison.Ordinal))
        {
            throw new ArgumentException("File path must be relative.", nameof(path));
        }

        var parts = normalized.Split('/', StringSplitOptions.RemoveEmptyEntries);
        if (parts.Length == 0
            || parts.Any(static part => part is "." or ".." || part.Contains('\0')))
        {
            throw new ArgumentException(
                "File path must contain only normal relative path segments.",
                nameof(path));
        }

        return string.Join("/", parts);
    }

    public static MontyFileMount? FindMount(
        IReadOnlyList<MontyFileMount> mounts,
        string virtualPath) =>
        mounts
            .Where(mount => PathMatchesMount(virtualPath, mount.MountPath))
            .OrderByDescending(static mount => mount.MountPath.Length)
            .FirstOrDefault();

    private static bool PathMatchesMount(string path, string mountPath) =>
        string.Equals(mountPath, "/", StringComparison.Ordinal)
            || string.Equals(path, mountPath, StringComparison.Ordinal)
            || path.StartsWith(mountPath + "/", StringComparison.Ordinal);
}
