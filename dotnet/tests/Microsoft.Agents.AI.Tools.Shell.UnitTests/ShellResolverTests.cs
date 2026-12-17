// Copyright (c) Microsoft. All rights reserved.

using System;
using System.IO;
using System.Runtime.InteropServices;

namespace Microsoft.Agents.AI.Tools.Shell.UnitTests;

/// <summary>
/// Tests for <see cref="ShellResolver"/>: bash-only flags like
/// <c>--noprofile</c> / <c>--norc</c> must only be passed to bash; other
/// POSIX shells (sh, zsh, dash, ash, ksh, busybox) reject or mishandle them.
/// Explicit shells must be fully qualified paths.
/// </summary>
[Collection(nameof(ShellResolverEnvironmentTestGroup))]
public class ShellResolverTests
{
    private static readonly string[] s_shCommandArgv = new[] { "-c", "echo hi" };
    private static readonly string[] s_bashCommandArgv = new[] { "--noprofile", "--norc", "-c", "echo hi" };
    private static readonly string[] s_bashPersistentArgv = new[] { "--noprofile", "--norc" };

    private static readonly bool s_isWindows = RuntimeInformation.IsOSPlatform(OSPlatform.Windows);

    // The test data uses POSIX paths; on Windows, map them to a fully qualified path with an extension
    // so they pass validation while keeping the same file name.
    private static ResolvedShell ResolveSingle(string binary) =>
        ShellResolver.ResolveArgv(new[] { s_isWindows ? "C:" + binary.Replace('/', '\\') + ".exe" : binary });

    [Theory]
    [InlineData("pwsh")]
    [InlineData("pwsh.exe")]
    [InlineData("bash")]
    [InlineData("./bash")]
    [InlineData(@".\pwsh.exe")]
    public void Resolve_PartialPath_ThrowsArgumentException(string shell)
    {
        // Act & Assert
        var exception = Assert.Throws<ArgumentException>(() => ShellResolver.Resolve(shell, "options.Shell"));
        Assert.Equal("options.Shell", exception.ParamName);
    }

    [Theory]
    [InlineData("pwsh")]
    [InlineData("pwsh.exe")]
    [InlineData("bash")]
    [InlineData("./bash")]
    [InlineData(@".\pwsh.exe")]
    public void ResolveArgv_PartialPath_ThrowsArgumentException(string shell)
    {
        // Act & Assert
        var exception = Assert.Throws<ArgumentException>(() => ShellResolver.ResolveArgv(new[] { shell, "-x" }, "options.ShellArgv"));
        Assert.Equal("options.ShellArgv", exception.ParamName);
    }

    [Fact]
    public void Resolve_NoExtension_ThrowsOnWindows()
    {
        Assert.SkipUnless(s_isWindows, "File extensions are only required on Windows.");

        // Act & Assert
        const string Shell = @"C:\tools\pwsh";
        _ = Assert.Throws<ArgumentException>(() => ShellResolver.Resolve(Shell));
        _ = Assert.Throws<ArgumentException>(() => ShellResolver.ResolveArgv([Shell]));
    }

    [Fact]
    public void Resolve_FullPath_IsUsedAsIs()
    {
        // Arrange
        var shell = s_isWindows ? @"C:\tools\pwsh.exe" : "/usr/local/bin/pwsh";

        // Act
        var resolved = ShellResolver.Resolve(shell);

        // Assert
        Assert.Equal(shell, resolved.Binary);
        Assert.Equal(ShellKind.PowerShell, resolved.Kind);
    }

    [Fact]
    public void Resolve_Default_ReturnsFullPath()
    {
        // Act
        var resolved = ShellResolver.Resolve();

        // Assert
        Assert.True(Path.IsPathFullyQualified(resolved.Binary), resolved.Binary);
    }

    /// <summary>An explicit shell takes precedence over the environment, which otherwise supplies the default.</summary>
    [Fact]
    public void Resolve_UsesEnvironmentUnlessExplicitlyOverridden()
    {
        // Arrange
        string configured = Path.Join(Path.GetTempPath(), "powershell.exe");
        string explicitlyRequested = Path.Join(Path.GetTempPath(), "bash.exe");
        string? original = Environment.GetEnvironmentVariable(ShellResolver.EnvVarName);

        try
        {
            Environment.SetEnvironmentVariable(ShellResolver.EnvVarName, configured);

            // Act
            var environmentShell = ShellResolver.Resolve();
            var explicitShell = ShellResolver.Resolve(explicitlyRequested);

            // Assert
            Assert.Equal(configured, environmentShell.Binary);
            Assert.Equal(ShellKind.PowerShell, environmentShell.Kind);
            Assert.Equal(explicitlyRequested, explicitShell.Binary);
            Assert.Equal(ShellKind.Bash, explicitShell.Kind);
        }
        finally
        {
            Environment.SetEnvironmentVariable(ShellResolver.EnvVarName, original);
        }
    }

    /// <summary>Windows selects the available PowerShell executable before falling back to cmd.</summary>
    [Fact]
    public void Resolve_OnWindows_FallsBackFromPowerShellToCmd()
    {
        Assert.SkipUnless(s_isWindows, "Windows shell selection is only used on Windows.");

        // Arrange
        DirectoryInfo directory = Directory.CreateTempSubdirectory("af-shell-resolution-");
        string powerShell = Path.Join(directory.FullName, "powershell.exe");
        string? originalPath = Environment.GetEnvironmentVariable("PATH");
        string? originalOverride = Environment.GetEnvironmentVariable(ShellResolver.EnvVarName);

        try
        {
            Environment.SetEnvironmentVariable("PATH", directory.FullName);
            Environment.SetEnvironmentVariable(ShellResolver.EnvVarName, null);
            File.WriteAllBytes(powerShell, []);

            // Act
            var withPowerShell = ShellResolver.Resolve();
            File.Delete(powerShell);
            var withoutPowerShell = ShellResolver.Resolve();

            // Assert
            Assert.Equal(powerShell, withPowerShell.Binary);
            Assert.Equal(ShellKind.PowerShell, withPowerShell.Kind);
            Assert.Equal("cmd.exe", Path.GetFileName(withoutPowerShell.Binary));
            Assert.True(Path.IsPathFullyQualified(withoutPowerShell.Binary));
            Assert.Equal(ShellKind.Cmd, withoutPowerShell.Kind);
        }
        finally
        {
            Environment.SetEnvironmentVariable("PATH", originalPath);
            Environment.SetEnvironmentVariable(ShellResolver.EnvVarName, originalOverride);
            File.Delete(powerShell);
            directory.Delete();
        }
    }

    /// <summary>Explicit PowerShell arguments precede the mode arguments, with command text kept in a single argument.</summary>
    [Fact]
    public void PowerShellArgv_PreservesPrefixAndCommandBoundariesInBothModes()
    {
        // Arrange
        string binary = Path.Join(Path.GetTempPath(), "powershell.exe");
        string workingDirectory = Path.Combine(Path.GetTempPath(), "working directory");
        const string Command = "Write-Output 'hello world'";
        string[] prefix = ["-WorkingDirectory", workingDirectory];
        var resolved = ShellResolver.ResolveArgv([binary, .. prefix]);

        // Act
        var stateless = resolved.StatelessArgvForCommand(Command);
        var persistent = resolved.PersistentArgv();

        // Assert
        Assert.Equal(binary, resolved.Binary);
        Assert.Equal(ShellKind.PowerShell, resolved.Kind);
        Assert.Equal([.. prefix, "-NoProfile", "-NoLogo", "-NonInteractive", "-Command", Command], stateless);
        Assert.Equal([.. prefix, "-NoProfile", "-NoLogo", "-NonInteractive", "-Command", "-"], persistent);
    }

    /// <summary>Isolates resolver tests that temporarily set process-wide environment variables.</summary>
    [CollectionDefinition(nameof(ShellResolverEnvironmentTestGroup), DisableParallelization = true)]
    public sealed class ShellResolverEnvironmentTestGroup;

    /// <summary>cmd supports single commands but reports that an interactive persistent session is unsupported.</summary>
    [Fact]
    public void CmdArgv_UsesCommandSwitchesAndRejectsPersistentMode()
    {
        // Arrange
        const string Command = "echo hello world";
        var resolved = ShellResolver.ResolveArgv([Path.Combine(Path.GetTempPath(), "cmd.exe")]);

        // Act
        var stateless = resolved.StatelessArgvForCommand(Command);
        var exception = Assert.Throws<NotSupportedException>(() => resolved.PersistentArgv());

        // Assert
        Assert.Equal(ShellKind.Cmd, resolved.Kind);
        Assert.Equal(["/d", "/c", Command], stateless);
        Assert.Contains("cmd.exe", exception.Message, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData("/bin/sh")]
    [InlineData("/bin/dash")]
    [InlineData("/bin/ash")]
    [InlineData("/usr/bin/busybox")]
    [InlineData("/usr/bin/zsh")]
    [InlineData("/bin/ksh")]
    public void ShVariants_StatelessArgv_OmitBashOnlyFlags(string binary)
    {
        var argv = ResolveSingle(binary).StatelessArgvForCommand("echo hi");

        Assert.Equal(s_shCommandArgv, argv);
        Assert.DoesNotContain("--noprofile", argv);
        Assert.DoesNotContain("--norc", argv);
    }

    [Theory]
    [InlineData("/bin/sh")]
    [InlineData("/bin/dash")]
    [InlineData("/bin/ash")]
    [InlineData("/usr/bin/busybox")]
    [InlineData("/usr/bin/zsh")]
    [InlineData("/bin/ksh")]
    public void ShVariants_PersistentArgv_OmitBashOnlyFlags(string binary)
    {
        var argv = ResolveSingle(binary).PersistentArgv();

        Assert.Empty(argv);
    }

    [Theory]
    [InlineData("/bin/bash")]
    [InlineData("/usr/local/bin/bash")]
    public void BashVariants_StatelessArgv_IncludeBashFlags(string binary)
    {
        var argv = ResolveSingle(binary).StatelessArgvForCommand("echo hi");

        Assert.Equal(s_bashCommandArgv, argv);
    }

    [Theory]
    [InlineData("/bin/bash")]
    [InlineData("/usr/local/bin/bash")]
    public void BashVariants_PersistentArgv_IncludeBashFlags(string binary)
    {
        var argv = ResolveSingle(binary).PersistentArgv();

        Assert.Equal(s_bashPersistentArgv, argv);
    }
}
