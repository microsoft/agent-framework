// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;

namespace Microsoft.Agents.AI.Monty.Internal;

internal static class MontyRuntimeResolver
{
    internal const string MontyExecutableEnvironmentVariable = "MONTY_EXECUTABLE_PATH";
    internal const string FileSystemBridgeEnvironmentVariable = "MONTY_FS_BRIDGE_PATH";

    public static string ResolveMontyExecutable(string? configuredPath) =>
        Resolve(
            executableName: OperatingSystem.IsWindows() ? "monty.exe" : "monty",
            optionName: nameof(MontyCodeActProviderOptions.MontyExecutablePath),
            environmentVariableName: MontyExecutableEnvironmentVariable,
            configuredPath,
            Environment.GetEnvironmentVariable(MontyExecutableEnvironmentVariable),
            GetSearchDirectories());

    public static string ResolveFileSystemBridgeExecutable(string? configuredPath) =>
        Resolve(
            executableName: OperatingSystem.IsWindows()
                ? "agent-framework-monty-fs-bridge.exe"
                : "agent-framework-monty-fs-bridge",
            optionName: nameof(MontyCodeActProviderOptions.FileSystemBridgeExecutablePath),
            environmentVariableName: FileSystemBridgeEnvironmentVariable,
            configuredPath,
            Environment.GetEnvironmentVariable(FileSystemBridgeEnvironmentVariable),
            GetSearchDirectories());

    internal static string Resolve(
        string executableName,
        string optionName,
        string environmentVariableName,
        string? configuredPath,
        string? environmentPath,
        IReadOnlyList<string> searchDirectories)
    {
        if (!string.IsNullOrWhiteSpace(configuredPath))
        {
            return Validate(configuredPath, optionName);
        }

        if (!string.IsNullOrWhiteSpace(environmentPath))
        {
            return Validate(environmentPath, environmentVariableName);
        }

        var candidates = searchDirectories
            .Where(static directory => !string.IsNullOrWhiteSpace(directory))
            .Select(directory => Path.GetFullPath(Path.Combine(directory, executableName)))
            .Distinct(PathComparer)
            .ToList();

        foreach (var candidate in candidates)
        {
            if (File.Exists(candidate))
            {
                return Validate(candidate, "application-local native assets");
            }
        }

        throw new InvalidOperationException(
            $"Could not locate '{executableName}'. Set {optionName}, set " +
            $"{environmentVariableName}, or place the executable in the application output " +
            "or its 'native' directory. PATH lookup is intentionally disabled.");
    }

    private static string[] GetSearchDirectories() =>
    [
        Path.Combine(AppContext.BaseDirectory, "native"),
        AppContext.BaseDirectory,
        Path.Combine(AppContext.BaseDirectory, "runtimes", RuntimeInformation.RuntimeIdentifier, "native"),
    ];

    private static string Validate(string path, string source)
    {
        if (!Path.IsPathFullyQualified(path))
        {
            throw new InvalidOperationException(
                $"The executable path from {source} must be absolute.");
        }

        string fullPath = Path.GetFullPath(path);
        if (OperatingSystem.IsWindows() && !Path.HasExtension(fullPath))
        {
            throw new InvalidOperationException($"The executable path from {source} must include a file extension on Windows.");
        }
        if (!File.Exists(fullPath))
        {
            throw new InvalidOperationException(
                $"The executable path from {source} does not exist.");
        }

        if (!OperatingSystem.IsWindows())
        {
            UnixFileMode mode = File.GetUnixFileMode(fullPath);
            const UnixFileMode ExecuteBits =
                UnixFileMode.UserExecute | UnixFileMode.GroupExecute | UnixFileMode.OtherExecute;
            if ((mode & ExecuteBits) == 0)
            {
                throw new InvalidOperationException(
                    $"The executable path from {source} is not executable.");
            }
        }

        return fullPath;
    }

    private static StringComparer PathComparer =>
        OperatingSystem.IsWindows() ? StringComparer.OrdinalIgnoreCase : StringComparer.Ordinal;
}
