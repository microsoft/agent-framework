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

        if (mount.Mode == MontyFileMountMode.Memory)
        {
            var paths = new HashSet<string>(StringComparer.Ordinal);
            ulong totalBytes = 0;
            foreach (var file in mount.InitialFiles)
            {
                if (!paths.Add(file.Path))
                {
                    throw new ArgumentException(
                        $"Duplicate initial file path '{file.Path}'.",
                        nameof(mount));
                }

                totalBytes = checked(totalBytes + (ulong)file.Data.Length);
            }

            if (totalBytes > mount.MemoryUsageLimit)
            {
                throw new ArgumentException(
                    "Initial memory-mount files exceed MemoryUsageLimit.",
                    nameof(mount));
            }

            return mount;
        }

        if (OperatingSystem.IsWindows())
        {
            throw new PlatformNotSupportedException(
                "Host-directory Monty mounts are disabled on Windows. Use a memory mount instead.");
        }

        var hostPath = Path.GetFullPath(mount.HostPath!);
        if (!Directory.Exists(hostPath))
        {
            throw new DirectoryNotFoundException($"Monty mount host path '{hostPath}' does not exist.");
        }

        return new MontyFileMount(
            hostPath,
            mount.MountPath,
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

    public static void ValidateHostMountBoundaries(IReadOnlyList<MontyFileMount> mounts)
    {
        // On macOS, a host volume can resolve a differently cased path beneath
        // a parent even though the ordinal guest router did not select the child.
        foreach (var parent in mounts)
        {
            if (parent.HostPath is not null && mounts.Any(child =>
                child.MountPath.Length > parent.MountPath.Length
                && PathMatchesMount(child.MountPath, parent.MountPath, StringComparison.OrdinalIgnoreCase)))
            {
                throw new ArgumentException("Monty does not support nested mounts under a host directory on macOS.", nameof(mounts));
            }
        }
    }

    public static MontyFileMount? FindMount(
        IReadOnlyList<MontyFileMount> mounts,
        string virtualPath) =>
        mounts
            .Where(mount => PathMatchesMount(virtualPath, mount.MountPath))
            .OrderByDescending(static mount => mount.MountPath.Length)
            .FirstOrDefault();

    private static bool PathMatchesMount(string path, string mountPath, StringComparison comparison = StringComparison.Ordinal) =>
        string.Equals(mountPath, "/", StringComparison.Ordinal)
            || string.Equals(path, mountPath, comparison)
            || path.StartsWith(mountPath + "/", comparison);
}
