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
    /// <summary>Copies all files recursively from <paramref name="sourceDir"/> into <paramref name="destDir"/>, excluding <c>bin</c> and <c>obj</c>.</summary>
    public static void CopySourceTree(string sourceDir, string destDir)
    {
        if (!Directory.Exists(sourceDir))
        {
            return;
        }

        Directory.CreateDirectory(destDir);
        foreach (string file in Directory.GetFiles(sourceDir))
        {
            File.Copy(file, Path.Combine(destDir, Path.GetFileName(file)), overwrite: true);
        }

        foreach (string dir in Directory.GetDirectories(sourceDir))
        {
            string name = Path.GetFileName(dir);
            if (string.Equals(name, "bin", StringComparison.OrdinalIgnoreCase)
                || string.Equals(name, "obj", StringComparison.OrdinalIgnoreCase))
            {
                continue;
            }

            CopySourceTree(dir, Path.Combine(destDir, name));
        }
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
