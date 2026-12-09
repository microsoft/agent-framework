// Copyright (c) Microsoft. All rights reserved.

using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace Harness_Step06_Freehand.Scenarios;

/// <summary>
/// Result returned by an external scenario verifier after an agent finishes running.
/// </summary>
/// <param name="Passed">Whether every host-side assertion in the verifier passed.</param>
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
    /// Independently verifies the agent's final workspace on fresh unseen verification inputs without trusting
    /// any test or data files the agent could have edited.
    /// </summary>
    Task<VerificationResult> VerifyAsync(string agentWorkspace, CancellationToken cancellationToken = default);
}

/// <summary>
/// Shared file-copy, safe file-read, and read-only Docker verification helpers used by native C# scenarios.
/// </summary>
internal static partial class ScenarioHelpers
{
    private const int MaxCopiedFiles = 200;
    private const int MaxVisitedEntries = 500;
    private const int MaxTraversalDepth = 16;
    private const long MaxCopiedBytes = 10 * 1024 * 1024;
    private const uint WinFileTypeDisk = 1;
    private const int SeekCur = 1;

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
    /// Opens a model-controlled file read-only without following symlinks and without blocking on named pipes/FIFOs,
    /// verifying the opened descriptor refers to a regular file before returning a <see cref="FileStream"/>.
    /// </summary>
    public static bool TryOpenRegularFileRead(string path, out FileStream? stream, out string error)
    {
        stream = null;
        error = string.Empty;

        if (IsSymlinkOrReparsePoint(path))
        {
            error = $"Rejected symbolic link or reparse point at '{path}'.";
            return false;
        }

        if (Directory.Exists(path))
        {
            error = $"Expected a regular file but found a directory at '{path}'.";
            return false;
        }

        if (OperatingSystem.IsWindows())
        {
            try
            {
                FileAttributes attrs = File.GetAttributes(path);
                if ((attrs & (FileAttributes.ReparsePoint | FileAttributes.Device | FileAttributes.Directory)) != 0)
                {
                    error = $"Rejected non-regular file at '{path}'.";
                    return false;
                }

                SafeFileHandle handle = File.OpenHandle(path, FileMode.Open, FileAccess.Read, FileShare.Read, FileOptions.None);
                if (GetFileType(handle) != WinFileTypeDisk)
                {
                    handle.Dispose();
                    error = $"Rejected non-regular file handle at '{path}'.";
                    return false;
                }

                stream = new FileStream(handle, FileAccess.Read);
                return true;
            }
            catch (IOException ex)
            {
                error = $"Failed to open '{path}': {ex.Message}";
                return false;
            }
            catch (UnauthorizedAccessException ex)
            {
                error = $"Access denied opening '{path}': {ex.Message}";
                return false;
            }
        }

        if (OperatingSystem.IsLinux() || OperatingSystem.IsMacOS())
        {
            int flags = GetPosixOpenNoFollowNonBlockFlags();
            int fd = PosixOpen(path, flags);
            if (fd < 0)
            {
                int errno = Marshal.GetLastPInvokeError();
                error = $"Rejected or unreadable file '{path}' (errno={errno}).";
                return false;
            }

            // FIFOs/named pipes and sockets return -1 (ESPIPE) on lseek; reject them on the opened descriptor.
            if (PosixLseek(fd, 0, SeekCur) < 0)
            {
                _ = PosixClose(fd);
                error = $"Rejected non-regular file (FIFO/pipe/socket) at '{path}'.";
                return false;
            }

            SafeFileHandle handle = new(fd, ownsHandle: true);
            stream = new FileStream(handle, FileAccess.Read);
            return true;
        }

        error = "Unsupported operating system for safe regular-file verification.";
        return false;
    }

    /// <summary>
    /// Reads up to <paramref name="maxBytes"/> from a regular, non-symlink file without blocking on FIFOs.
    /// </summary>
    public static bool TryReadBoundedBytes(string path, int maxBytes, out byte[] bytes, out string error)
    {
        bytes = [];
        if (!TryOpenRegularFileRead(path, out FileStream? fs, out error) || fs is null)
        {
            return false;
        }

        using (fs)
        {
            using MemoryStream ms = new();
            byte[] buffer = new byte[8192];
            int totalRead = 0;

            while (true)
            {
                int toRead = Math.Min(buffer.Length, maxBytes - totalRead + 1);
                int read = fs.Read(buffer, 0, toRead);
                if (read == 0)
                {
                    bytes = ms.ToArray();
                    error = string.Empty;
                    return true;
                }

                totalRead += read;
                if (totalRead > maxBytes)
                {
                    error = $"File '{path}' exceeds maximum allowed size ({maxBytes:N0} bytes).";
                    return false;
                }

                ms.Write(buffer, 0, read);
            }
        }
    }

    /// <summary>
    /// Copies only regular <c>*.cs</c> files recursively from <paramref name="sourceDir"/> into <paramref name="destDir"/>,
    /// excluding <c>bin</c>, <c>obj</c>, project files, MSBuild props/targets, symlinks, and non-regular files,
    /// while bounding traversal depth, total visited entries, copied files, and total bytes.
    /// </summary>
    public static void CopyCSharpSourcesOnly(string sourceDir, string destDir)
    {
        int copiedFiles = 0;
        int visitedEntries = 0;
        long copiedBytes = 0;
        CopyCSharpSourcesCore(sourceDir, destDir, depth: 0, ref visitedEntries, ref copiedFiles, ref copiedBytes);
    }

    private static void CopyCSharpSourcesCore(
        string sourceDir,
        string destDir,
        int depth,
        ref int visitedEntries,
        ref int copiedFiles,
        ref long copiedBytes)
    {
        if (depth > MaxTraversalDepth)
        {
            throw new InvalidOperationException($"Source tree exceeded maximum directory depth ({MaxTraversalDepth}).");
        }

        if (IsSymlinkOrReparsePoint(sourceDir))
        {
            throw new InvalidOperationException($"Rejected symbolic link or reparse point at '{sourceDir}'.");
        }

        if (!Directory.Exists(sourceDir))
        {
            return;
        }

        visitedEntries++;
        if (visitedEntries > MaxVisitedEntries)
        {
            throw new InvalidOperationException($"Source tree exceeded maximum visited entries limit ({MaxVisitedEntries}).");
        }

        Directory.CreateDirectory(destDir);
        foreach (string file in Directory.EnumerateFiles(sourceDir))
        {
            visitedEntries++;
            if (visitedEntries > MaxVisitedEntries)
            {
                throw new InvalidOperationException($"Source tree exceeded maximum visited entries limit ({MaxVisitedEntries}).");
            }

            if (!file.EndsWith(".cs", StringComparison.OrdinalIgnoreCase))
            {
                continue;
            }

            copiedFiles++;
            if (copiedFiles > MaxCopiedFiles)
            {
                throw new InvalidOperationException($"Source tree exceeded maximum copied file limit ({MaxCopiedFiles}).");
            }

            string fileName = Path.GetFileName(file);
            if (string.IsNullOrEmpty(fileName) || Path.IsPathRooted(fileName))
            {
                throw new InvalidOperationException($"Invalid source file name '{fileName}'.");
            }

            string destFile = Path.Join(destDir, fileName);
            CopyBoundedRegularFile(file, destFile, ref copiedBytes);
        }

        foreach (string dir in Directory.EnumerateDirectories(sourceDir))
        {
            string name = Path.GetFileName(dir);
            if (string.IsNullOrEmpty(name) || Path.IsPathRooted(name))
            {
                throw new InvalidOperationException($"Invalid subdirectory name '{name}'.");
            }

            if (string.Equals(name, "bin", StringComparison.OrdinalIgnoreCase)
                || string.Equals(name, "obj", StringComparison.OrdinalIgnoreCase))
            {
                continue;
            }

            CopyCSharpSourcesCore(dir, Path.Join(destDir, name), depth + 1, ref visitedEntries, ref copiedFiles, ref copiedBytes);
        }
    }

    private static void CopyBoundedRegularFile(string sourceFile, string destFile, ref long totalCopiedBytes)
    {
        if (!TryOpenRegularFileRead(sourceFile, out FileStream? input, out string openError) || input is null)
        {
            throw new InvalidOperationException(openError);
        }

        using (input)
        using (FileStream output = new(destFile, FileMode.Create, FileAccess.Write, FileShare.None))
        {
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
    }

    /// <summary>
    /// Reads a UTF-8 regular file under <paramref name="workspaceRoot"/> while rejecting symlinks, FIFOs,
    /// path traversal, and files exceeding <paramref name="maxBytes"/>.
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

            current = Path.Join(current, segment);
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

        if (!TryReadBoundedBytes(fullPath, maxBytes, out byte[] bytes, out error))
        {
            return false;
        }

        content = System.Text.Encoding.UTF8.GetString(bytes);
        return true;
    }

    /// <summary>Writes a UTF-8 (no BOM) text file with Linux LF line endings, creating parent directories if needed.</summary>
    public static void WriteText(string root, string relativePath, string content)
    {
        string fullPath = Path.Join(root, relativePath.Replace('/', Path.DirectorySeparatorChar));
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
    /// Runs a verification driver inside a fresh offline .NET 11 Docker container with <c>/workspace</c> mounted
    /// read-only and returns the raw JSON payload emitted between <paramref name="beginMarker"/> and
    /// <paramref name="endMarker"/> so all assertions execute on the trusted host process.
    /// </summary>
    public static async Task<(bool RanCleanly, string? JsonPayload, string Diagnostic)> RunDotNetJsonDriverInDockerAsync(
        string cleanVerifyWorkspace,
        string driverProjectName,
        string beginMarker,
        string endMarker,
        int timeoutSeconds,
        CancellationToken cancellationToken)
    {
        // Route all MSBuild obj/bin output to /tmp/artifacts and disable native apphost so the verifier
        // can mount /workspace read-only (:ro) and prevent submitted code from modifying tests or data.
        WriteText(cleanVerifyWorkspace, "Directory.Build.props", """
            <Project>
              <PropertyGroup>
                <UseArtifactsOutput>true</UseArtifactsOutput>
                <ArtifactsPath>/tmp/artifacts</ArtifactsPath>
                <UseAppHost>false</UseAppHost>
                <UseSharedCompilation>false</UseSharedCompilation>
              </PropertyGroup>
            </Project>
            """);

        string command =
            $"dotnet build --tl:off --disable-build-servers /workspace/{driverProjectName}/{driverProjectName}.csproj && " +
            $"dotnet /tmp/artifacts/bin/{driverProjectName}/debug/{driverProjectName}.dll";

        await using var shell = FreehandShell.CreateDockerExecutor(
            cleanVerifyWorkspace,
            fixedTimeout: null,
            mountReadonly: true,
            maxOutputBytes: 2 * 1024 * 1024);
        await shell.InitializeAsync(cancellationToken).ConfigureAwait(false);
        // Bound both stdout (2 MiB for JSON payload) and stderr (64 KiB) inside the container before bytes cross to host.
        var result = await FreehandShell.RunBoundedInContainerAsync(
            shell,
            command,
            timeoutSeconds: timeoutSeconds,
            defaultTimeoutSeconds: timeoutSeconds,
            maxStdoutBytes: 2 * 1024 * 1024,
            maxStderrBytes: FreehandShell.ContainerStreamCapBytes,
            persistState: false,
            cancellationToken).ConfigureAwait(false);
        string combined = result.FormatForModel();
        string truncated = combined.Length > 2000 ? combined[..2000] + "..." : combined;

        if (result.TimedOut)
        {
            return (false, null, $"verifier timed out after {timeoutSeconds}s\n{truncated}");
        }

        if (result.ExitCode != 0)
        {
            return (false, null, $"exit code {result.ExitCode}\n{truncated}");
        }

        int start = result.Stdout.IndexOf(beginMarker, StringComparison.Ordinal);
        int end = start >= 0 ? result.Stdout.IndexOf(endMarker, start + beginMarker.Length, StringComparison.Ordinal) : -1;
        if (start < 0 || end < 0)
        {
            return (false, null, $"driver output missing result payload\n{truncated}");
        }

        // Reject duplicate markers so earlier injected stdout cannot shadow the driver's real payload.
        if (result.Stdout.IndexOf(beginMarker, start + beginMarker.Length, StringComparison.Ordinal) >= 0
            || result.Stdout.IndexOf(endMarker, end + endMarker.Length, StringComparison.Ordinal) >= 0)
        {
            return (false, null, $"driver output contained duplicate result markers\n{truncated}");
        }

        string json = result.Stdout[(start + beginMarker.Length)..end].Trim();
        return (true, json, truncated);
    }

    private static int GetPosixOpenNoFollowNonBlockFlags()
    {
        if (OperatingSystem.IsMacOS())
        {
            // macOS: O_RDONLY (0) | O_NONBLOCK (0x0004) | O_NOFOLLOW (0x0100).
            return 0x0004 | 0x0100;
        }

        // Linux: O_RDONLY (0) | O_NONBLOCK (0x0800) | O_NOFOLLOW (0x8000 on Arm/Arm64, 0x20000 on x64).
        // Use ProcessArchitecture because these flags are passed to the current process's libc.
        int noFollow = RuntimeInformation.ProcessArchitecture is Architecture.Arm64 or Architecture.Arm
            ? 0x8000
            : 0x20000;
        return 0x0800 | noFollow;
    }

    [LibraryImport("kernel32.dll")]
    [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
    private static partial uint GetFileType(SafeFileHandle hFile);

    [LibraryImport("libc", EntryPoint = "open", SetLastError = true, StringMarshalling = StringMarshalling.Utf8)]
    [DefaultDllImportSearchPaths(DllImportSearchPath.SafeDirectories)]
    private static partial int PosixOpen(string pathname, int flags);

    [LibraryImport("libc", EntryPoint = "lseek", SetLastError = true)]
    [DefaultDllImportSearchPaths(DllImportSearchPath.SafeDirectories)]
    private static partial nint PosixLseek(int fd, nint offset, int whence);

    [LibraryImport("libc", EntryPoint = "close")]
    [DefaultDllImportSearchPaths(DllImportSearchPath.SafeDirectories)]
    private static partial int PosixClose(int fd);
}
