// Copyright (c) Microsoft. All rights reserved.

using System;
using System.IO;
using Microsoft.Agents.AI.Monty.Internal;

namespace Microsoft.Agents.AI.Monty.UnitTests;

public sealed class MontyRuntimeResolverTests
{
    [Fact]
    public void Resolve_ConfiguredPathTakesPrecedence()
    {
        // Arrange
        string directory = CreateTemporaryDirectory();
        try
        {
            string configured = CreateExecutable(directory, "configured");
            string environment = CreateExecutable(directory, "environment");
            _ = CreateExecutable(directory, "monty");

            // Act
            string resolved = MontyRuntimeResolver.Resolve(
                "monty",
                "ConfiguredPath",
                "MONTY_PATH",
                configured,
                environment,
                [directory]);

            // Assert
            Assert.Equal(configured, resolved);
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    [Fact]
    public void Resolve_UsesEnvironmentPathBeforeDiscovery()
    {
        // Arrange
        string directory = CreateTemporaryDirectory();
        try
        {
            string environment = CreateExecutable(directory, "environment");
            _ = CreateExecutable(directory, "monty");

            // Act
            string resolved = MontyRuntimeResolver.Resolve(
                "monty",
                "ConfiguredPath",
                "MONTY_PATH",
                configuredPath: null,
                environment,
                [directory]);

            // Assert
            Assert.Equal(environment, resolved);
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    [Fact]
    public void Resolve_FindsApplicationLocalExecutable()
    {
        // Arrange
        string directory = CreateTemporaryDirectory();
        try
        {
            string nativeDirectory = Path.Combine(directory, "native");
            string executable = CreateExecutable(nativeDirectory, "monty");

            // Act
            string resolved = MontyRuntimeResolver.Resolve(
                Path.GetFileName(executable),
                "ConfiguredPath",
                "MONTY_PATH",
                configuredPath: null,
                environmentPath: null,
                [nativeDirectory, directory]);

            // Assert
            Assert.Equal(executable, resolved);
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    [Fact]
    public void Resolve_WindowsRejectsAnAmbiguousExtensionlessOverride()
    {
        // Arrange
        Assert.SkipUnless(OperatingSystem.IsWindows(), "Windows can append .exe during process startup.");
        var directory = CreateTemporaryDirectory();
        try
        {
            var path = Path.Combine(directory, "monty");
            File.WriteAllText(path, string.Empty);
            _ = CreateExecutable(directory, "monty");

            // Act
            var error = Assert.Throws<InvalidOperationException>(() =>
                MontyRuntimeResolver.Resolve("monty.exe", "ConfiguredPath", "MONTY_PATH", path, null, [directory]));

            // Assert
            Assert.Contains("extension", error.Message, StringComparison.Ordinal);
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    [Fact]
    public void Resolve_InvalidOverrideFailsWithoutFallingBackOrDisclosingThePath()
    {
        // Arrange
        string directory = CreateTemporaryDirectory();
        try
        {
            string valid = CreateExecutable(directory, "monty");
            string missing = Path.Combine(directory, "private-missing");

            // Act
            var relative = Assert.Throws<InvalidOperationException>(() =>
                MontyRuntimeResolver.Resolve("monty", "ConfiguredPath", "MONTY_PATH", "private-relative", valid, [directory]));
            var absent = Assert.Throws<InvalidOperationException>(() =>
                MontyRuntimeResolver.Resolve("monty", "ConfiguredPath", "MONTY_PATH", null, missing, [directory]));

            // Assert
            Assert.Contains("ConfiguredPath", relative.Message, StringComparison.Ordinal);
            Assert.Contains("MONTY_PATH", absent.Message, StringComparison.Ordinal);
            Assert.DoesNotContain("private", relative.Message, StringComparison.Ordinal);
            Assert.DoesNotContain("private", absent.Message, StringComparison.Ordinal);
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    [Fact]
    public void Resolve_DoesNotSkipANonExecutableLocalAsset()
    {
        // Arrange
        Assert.SkipWhen(OperatingSystem.IsWindows(), "Executable mode bits are Unix-specific.");
        string directory = CreateTemporaryDirectory();
        try
        {
            string native = Path.Combine(directory, "native");
            Directory.CreateDirectory(native);
            File.WriteAllText(Path.Combine(native, "monty"), string.Empty);
            _ = CreateExecutable(directory, "monty");

            // Act
            var error = Assert.Throws<InvalidOperationException>(() =>
                MontyRuntimeResolver.Resolve("monty", "ConfiguredPath", "MONTY_PATH", null, null, [native, directory]));

            // Assert
            Assert.Contains("not executable", error.Message, StringComparison.Ordinal);
            Assert.DoesNotContain(directory, error.Message, StringComparison.Ordinal);
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    [Fact]
    public void Resolve_DoesNotFallBackToPath()
    {
        // Arrange
        string directory = CreateTemporaryDirectory();
        try
        {
            // Act
            var exception = Assert.Throws<InvalidOperationException>(() =>
                MontyRuntimeResolver.Resolve(
                    "monty",
                    "ConfiguredPath",
                    "MONTY_PATH",
                    configuredPath: null,
                    environmentPath: null,
                    [directory]));

            // Assert
            Assert.Contains("PATH lookup is intentionally disabled", exception.Message);
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    private static string CreateTemporaryDirectory()
    {
        string directory = Path.Combine(
            Path.GetTempPath(),
            "agent-framework-monty-resolver-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(directory);
        return directory;
    }

    private static string CreateExecutable(string directory, string name)
    {
        Directory.CreateDirectory(directory);
        string path = Path.GetFullPath(Path.Combine(directory, OperatingSystem.IsWindows() ? name + ".exe" : name));
        File.WriteAllText(path, string.Empty);
        if (!OperatingSystem.IsWindows())
        {
            File.SetUnixFileMode(
                path,
                UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
        }
        return path;
    }
}
