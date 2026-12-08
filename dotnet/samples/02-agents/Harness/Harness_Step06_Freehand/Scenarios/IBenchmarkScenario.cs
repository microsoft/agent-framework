// Copyright (c) Microsoft. All rights reserved.

namespace Harness_Step06_Freehand.Scenarios;

/// <summary>
/// Result returned by an external, tamper-resistant scenario verifier after an agent finishes running.
/// </summary>
/// <param name="Passed">Whether every assertion in the external verifier passed.</param>
/// <param name="Summary">Short one-line human-readable summary of the verification outcome.</param>
/// <param name="Details">Detailed verifier output (truncated if long) for diagnostics.</param>
internal sealed record VerificationResult(bool Passed, string Summary, string Details);

/// <summary>
/// Defines a self-contained native C# (.NET 11) task workspace and an independent external verifier.
/// </summary>
internal interface IBenchmarkScenario
{
    /// <summary>Short unique identifier used on the CLI and in benchmark tables.</summary>
    string Id { get; }

    /// <summary>Human-readable title describing what the task tests.</summary>
    string Title { get; }

    /// <summary>Recommended USD budget cap for this scenario.</summary>
    double BudgetUsd { get; }

    /// <summary>Context-token limit applied to Freehand (and matched to HarnessAgent's compaction input budget).</summary>
    int ContextLimitTokens { get; }

    /// <summary>
    /// Populates <paramref name="workspace"/> with the initial task files and returns the user prompt.
    /// </summary>
    string CreateWorkspace(string workspace);

    /// <summary>
    /// Applies a known-good reference solution to <paramref name="workspace"/> for offline harness self-testing.
    /// </summary>
    void ApplyReferenceSolution(string workspace);

    /// <summary>
    /// Independently verifies the agent's final workspace without trusting any test or data files the agent could have edited.
    /// </summary>
    Task<VerificationResult> VerifyAsync(string agentWorkspace, CancellationToken cancellationToken = default);
}

/// <summary>
/// Shared file-copy and Docker verification helpers used by native C# scenarios.
/// </summary>
internal static class ScenarioHelpers
{
    private const int MaxCopiedFiles = 200;
    private const long MaxCopiedBytes = 10 * 1024 * 1024;

    /// <summary>Best-effort recursive directory deletion for temporary sample workspaces.</summary>
    public static void TryDeleteDirectory(string path)
    {
        try
        {
            if (Directory.Exists(path))
            {
                Directory.Delete(path, recursive: true);
            }
        }
        catch (IOException)
        {
            // Ignore transient file locks during temporary workspace cleanup.
        }
        catch (UnauthorizedAccessException)
        {
            // Ignore permission issues during temporary workspace cleanup.
        }
    }

    /// <summary>
    /// Returns <see langword="true"/> when <paramref name="path"/> is a symbolic link or reparse point.
    /// </summary>
    public static bool IsSymlinkOrReparsePoint(string path)
    {
        if (!File.Exists(path) && !Directory.Exists(path))
        {
            return false;
        }

        try
        {
            FileSystemInfo info = Directory.Exists(path) ? new DirectoryInfo(path) : new FileInfo(path);
            return info.LinkTarget is not null || (info.Attributes & FileAttributes.ReparsePoint) != 0;
        }
        catch (IOException)
        {
            return true;
        }
        catch (UnauthorizedAccessException)
        {
            return true;
        }
    }

    /// <summary>
    /// Copies all regular files recursively from <paramref name="sourceDir"/> into <paramref name="destDir"/>,
    /// excluding <c>bin</c> and <c>obj</c>, rejecting symlinks/reparse points and enforcing file/size limits.
    /// </summary>
    public static void CopySourceTree(string sourceDir, string destDir)
    {
        int copiedFiles = 0;
        long copiedBytes = 0;
        CopySourceTreeCore(sourceDir, destDir, ref copiedFiles, ref copiedBytes);
    }

    private static void CopySourceTreeCore(string sourceDir, string destDir, ref int copiedFiles, ref long copiedBytes)
    {
        if (IsSymlinkOrReparsePoint(sourceDir))
        {
            throw new InvalidOperationException($"Rejected symbolic link or reparse point at '{sourceDir}'.");
        }

        if (!Directory.Exists(sourceDir))
        {
            return;
        }

        Directory.CreateDirectory(destDir);
        foreach (string file in Directory.GetFiles(sourceDir))
        {
            if (IsSymlinkOrReparsePoint(file))
            {
                throw new InvalidOperationException($"Rejected symbolic link or reparse point at '{file}'.");
            }

            copiedFiles++;
            if (copiedFiles > MaxCopiedFiles)
            {
                throw new InvalidOperationException($"Source tree exceeded maximum copied file limit ({MaxCopiedFiles}).");
            }

            string destFile = Path.Combine(destDir, Path.GetFileName(file));
            CopyBoundedFile(file, destFile, ref copiedBytes);
        }

        foreach (string dir in Directory.GetDirectories(sourceDir))
        {
            string name = Path.GetFileName(dir);
            if (string.Equals(name, "bin", StringComparison.OrdinalIgnoreCase)
                || string.Equals(name, "obj", StringComparison.OrdinalIgnoreCase))
            {
                continue;
            }

            CopySourceTreeCore(dir, Path.Combine(destDir, name), ref copiedFiles, ref copiedBytes);
        }
    }

    private static void CopyBoundedFile(string sourceFile, string destFile, ref long totalCopiedBytes)
    {
        using FileStream input = new(sourceFile, FileMode.Open, FileAccess.Read, FileShare.Read);
        using FileStream output = new(destFile, FileMode.Create, FileAccess.Write, FileShare.None);
        byte[] buffer = new byte[8192];
        int read;
        while ((read = input.Read(buffer, 0, buffer.Length)) > 0)
        {
            totalCopiedBytes += read;
            if (totalCopiedBytes > MaxCopiedBytes)
            {
                throw new InvalidOperationException($"Source tree exceeded maximum copied size ({MaxCopiedBytes:N0} bytes).");
            }

            output.Write(buffer, 0, read);
        }
    }

    /// <summary>
    /// Reads a UTF-8 text file under <paramref name="workspaceRoot"/> while rejecting symlinks/reparse points
    /// on every path segment and capping the number of bytes read to prevent unbounded memory exhaustion.
    /// </summary>
    public static bool TryReadBoundedWorkspaceFile(
        string workspaceRoot,
        string relativePath,
        int maxBytes,
        out string content,
        out string error)
    {
        content = string.Empty;
        error = string.Empty;

        string normalizedRoot = Path.GetFullPath(workspaceRoot);
        if (IsSymlinkOrReparsePoint(normalizedRoot))
        {
            error = $"Workspace root '{relativePath}' cannot be a symbolic link or reparse point.";
            return false;
        }

        string[] segments = relativePath.Split(['/', '\\'], StringSplitOptions.RemoveEmptyEntries);
        string current = normalizedRoot;
        foreach (string segment in segments)
        {
            if (string.Equals(segment, "..", StringComparison.Ordinal))
            {
                error = $"Invalid relative path '{relativePath}'.";
                return false;
            }

            current = Path.Combine(current, segment);
            if (IsSymlinkOrReparsePoint(current))
            {
                error = $"Rejected symbolic link or reparse point while reading '{relativePath}'.";
                return false;
            }
        }

        string fullPath = Path.GetFullPath(current);
        string rootPrefix = normalizedRoot.EndsWith(Path.DirectorySeparatorChar)
            ? normalizedRoot
            : normalizedRoot + Path.DirectorySeparatorChar;
        if (!fullPath.StartsWith(rootPrefix, StringComparison.OrdinalIgnoreCase))
        {
            error = $"Path '{relativePath}' escapes the workspace root.";
            return false;
        }

        if (!File.Exists(fullPath))
        {
            error = $"Missing {relativePath}";
            return false;
        }

        using FileStream fs = new(fullPath, FileMode.Open, FileAccess.Read, FileShare.Read);
        using MemoryStream ms = new();
        byte[] buffer = new byte[8192];
        int totalRead = 0;
        while (true)
        {
            int toRead = Math.Min(buffer.Length, maxBytes - totalRead + 1);
            int read = fs.Read(buffer, 0, toRead);
            if (read == 0)
            {
                break;
            }

            totalRead += read;
            if (totalRead > maxBytes)
            {
                error = $"File '{relativePath}' exceeds maximum allowed size ({maxBytes:N0} bytes).";
                return false;
            }

            ms.Write(buffer, 0, read);
        }

        content = System.Text.Encoding.UTF8.GetString(ms.ToArray());
        return true;
    }

    /// <summary>Writes a UTF-8 (no BOM) text file with Linux LF line endings, creating parent directories if needed.</summary>
    public static void WriteText(string root, string relativePath, string content)
    {
        string fullPath = Path.Combine(root, relativePath.Replace('/', Path.DirectorySeparatorChar));
        string? dir = Path.GetDirectoryName(fullPath);
        if (!string.IsNullOrEmpty(dir))
        {
            Directory.CreateDirectory(dir);
        }

        // Normalize CRLF to LF so files written on Windows match Linux container tools and JSON serialization.
        string normalized = content.Replace("\r\n", "\n", StringComparison.Ordinal);
        File.WriteAllText(fullPath, normalized, new System.Text.UTF8Encoding(encoderShouldEmitUTF8Identifier: false));
    }

    /// <summary>
    /// Runs a verification command inside a fresh offline .NET 11 Docker container against a clean copy of the workspace.
    /// </summary>
    public static async Task<VerificationResult> RunDotNetVerifierInDockerAsync(
        string cleanVerifyWorkspace,
        string command,
        string expectedMarker,
        int timeoutSeconds,
        CancellationToken cancellationToken)
    {
        await using var shell = FreehandShell.CreateDockerExecutor(
            cleanVerifyWorkspace,
            fixedTimeout: TimeSpan.FromSeconds(timeoutSeconds));
        await shell.InitializeAsync(cancellationToken).ConfigureAwait(false);
        var result = await shell.RunAsync(command, cancellationToken).ConfigureAwait(false);
        string combined = result.FormatForModel();
        bool passed = !result.TimedOut
            && result.ExitCode == 0
            && result.Stdout.Contains(expectedMarker, StringComparison.Ordinal);
        string summary = passed
            ? $"PASS ({expectedMarker})"
            : result.TimedOut
                ? $"FAIL (verifier timed out after {timeoutSeconds}s)"
                : $"FAIL (exit code {result.ExitCode})";
        string details = combined.Length > 2000 ? combined[..2000] + "..." : combined;
        return new VerificationResult(passed, summary, details);
    }
}
