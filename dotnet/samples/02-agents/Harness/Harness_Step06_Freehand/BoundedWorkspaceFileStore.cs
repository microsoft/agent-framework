// Copyright (c) Microsoft. All rights reserved.

using System.Text;
using Harness_Step06_Freehand.Scenarios;
using Microsoft.Agents.AI;

namespace Harness_Step06_Freehand;

/// <summary>
/// Bounded, regular-file-only <see cref="AgentFileStore"/> for host-side <see cref="FileAccessProvider"/> access
/// over a Docker-writable workspace.
/// </summary>
/// <remarks>
/// Rejects symbolic links, reparse points, FIFOs/named pipes, sockets, and oversized files before reading or
/// writing, so auto-approved <c>file_access_*</c> calls cannot hang on Linux FIFOs or exhaust host memory on
/// large sparse files created inside the container.
/// </remarks>
internal sealed class BoundedWorkspaceFileStore : AgentFileStore
{
    private static readonly Encoding s_utf8NoBom = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);
    private readonly string _rootPath;
    private readonly int _maxFileBytes;

    public BoundedWorkspaceFileStore(string rootPath, int maxFileBytes = 2 * 1024 * 1024)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(rootPath);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(maxFileBytes);
        this._rootPath = Path.GetFullPath(rootPath);
        this._maxFileBytes = maxFileBytes;
        Directory.CreateDirectory(this._rootPath);
    }

    /// <inheritdoc />
    public override async Task WriteAsync(string path, string content, CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(content);
        string fullPath = this.ResolveValidatedPath(path, allowMissingLeaf: true);
        byte[] payload = s_utf8NoBom.GetBytes(content);
        if (payload.Length > this._maxFileBytes)
        {
            throw new IOException($"Content for '{path}' exceeds maximum allowed size ({this._maxFileBytes:N0} bytes).");
        }

        string parentDir = Path.GetDirectoryName(fullPath)
            ?? throw new InvalidOperationException($"Cannot resolve parent directory for '{path}'.");
        Directory.CreateDirectory(parentDir);

        // Atomic write via sibling temp file so replacing a symlink replaces the link rather than its target.
        string tempPath = Path.Join(parentDir, $".af-write.{Guid.NewGuid():N}.tmp");
        try
        {
            await using (FileStream fs = new(tempPath, FileMode.CreateNew, FileAccess.Write, FileShare.None, bufferSize: 4096, useAsync: true))
            {
                await fs.WriteAsync(payload, cancellationToken).ConfigureAwait(false);
                await fs.FlushAsync(cancellationToken).ConfigureAwait(false);
            }

            File.Move(tempPath, fullPath, overwrite: true);
        }
        catch
        {
            try
            {
                if (File.Exists(tempPath))
                {
                    File.Delete(tempPath);
                }
            }
            catch (IOException)
            {
                // Best-effort temp cleanup.
            }
            catch (UnauthorizedAccessException)
            {
                // Best-effort temp cleanup.
            }

            throw;
        }
    }

    /// <inheritdoc />
    public override Task<string?> ReadAsync(string path, CancellationToken cancellationToken = default)
    {
        cancellationToken.ThrowIfCancellationRequested();
        string fullPath = this.ResolveValidatedPath(path, allowMissingLeaf: true);
        if (!File.Exists(fullPath))
        {
            return Task.FromResult<string?>(null);
        }

        if (!ScenarioHelpers.TryReadBoundedBytes(fullPath, this._maxFileBytes, out byte[] bytes, out string error))
        {
            throw new IOException(error);
        }

        return Task.FromResult<string?>(s_utf8NoBom.GetString(bytes));
    }

    /// <inheritdoc />
    public override Task<bool> DeleteAsync(string path, CancellationToken cancellationToken = default)
    {
        cancellationToken.ThrowIfCancellationRequested();
        string fullPath = this.ResolveValidatedPath(path, allowMissingLeaf: true);
        if (!File.Exists(fullPath))
        {
            return Task.FromResult(false);
        }

        File.Delete(fullPath);
        return Task.FromResult(true);
    }

    /// <inheritdoc />
    public override Task<IReadOnlyList<FileStoreEntry>> ListChildrenAsync(string directory, CancellationToken cancellationToken = default)
    {
        cancellationToken.ThrowIfCancellationRequested();
        string fullDir = string.IsNullOrWhiteSpace(directory)
            ? this._rootPath
            : this.ResolveValidatedPath(directory, allowMissingLeaf: true);

        if (ScenarioHelpers.IsSymlinkOrReparsePoint(fullDir) || !Directory.Exists(fullDir))
        {
            return Task.FromResult<IReadOnlyList<FileStoreEntry>>([]);
        }

        List<FileStoreEntry> entries = [];
        foreach (string subDir in Directory.GetDirectories(fullDir).OrderBy(d => d, StringComparer.Ordinal))
        {
            if (ScenarioHelpers.IsSymlinkOrReparsePoint(subDir))
            {
                continue;
            }

            entries.Add(new FileStoreEntry { Name = Path.GetFileName(subDir), Type = FileStoreEntry.Directory });
        }

        foreach (string file in Directory.GetFiles(fullDir).OrderBy(f => f, StringComparer.Ordinal))
        {
            if (ScenarioHelpers.IsSymlinkOrReparsePoint(file))
            {
                continue;
            }

            entries.Add(new FileStoreEntry { Name = Path.GetFileName(file), Type = FileStoreEntry.File });
        }

        return Task.FromResult<IReadOnlyList<FileStoreEntry>>(entries);
    }

    /// <inheritdoc />
    public override Task<bool> FileExistsAsync(string path, CancellationToken cancellationToken = default)
    {
        cancellationToken.ThrowIfCancellationRequested();
        string fullPath = this.ResolveValidatedPath(path, allowMissingLeaf: true);
        return Task.FromResult(File.Exists(fullPath) && !ScenarioHelpers.IsSymlinkOrReparsePoint(fullPath));
    }

    /// <inheritdoc />
    public override Task CreateDirectoryAsync(string path, CancellationToken cancellationToken = default)
    {
        cancellationToken.ThrowIfCancellationRequested();
        string fullPath = this.ResolveValidatedPath(path, allowMissingLeaf: true);
        Directory.CreateDirectory(fullPath);
        return Task.CompletedTask;
    }

    private string ResolveValidatedPath(string relativePath, bool allowMissingLeaf)
    {
        if (ScenarioHelpers.IsSymlinkOrReparsePoint(this._rootPath))
        {
            throw new IOException("Workspace root cannot be a symbolic link or reparse point.");
        }

        string[] segments = relativePath.Split(['/', '\\'], StringSplitOptions.RemoveEmptyEntries);
        if (segments.Length == 0)
        {
            throw new ArgumentException("Path cannot be empty.", nameof(relativePath));
        }

        string current = this._rootPath;
        for (int i = 0; i < segments.Length; i++)
        {
            string segment = segments[i];
            if (string.Equals(segment, "..", StringComparison.Ordinal) || string.Equals(segment, ".", StringComparison.Ordinal))
            {
                throw new InvalidOperationException($"Path segment '{segment}' is not allowed in '{relativePath}'.");
            }

            current = Path.Join(current, segment);
            bool exists = File.Exists(current) || Directory.Exists(current);
            if (exists && ScenarioHelpers.IsSymlinkOrReparsePoint(current))
            {
                throw new IOException($"Rejected symbolic link or reparse point at '{relativePath}'.");
            }

            if (!exists && !allowMissingLeaf && i == segments.Length - 1)
            {
                throw new FileNotFoundException($"File not found: {relativePath}");
            }
        }

        string fullPath = Path.GetFullPath(current);
        string rootPrefix = this._rootPath.EndsWith(Path.DirectorySeparatorChar)
            ? this._rootPath
            : this._rootPath + Path.DirectorySeparatorChar;
        if (!fullPath.StartsWith(rootPrefix, StringComparison.OrdinalIgnoreCase))
        {
            throw new InvalidOperationException($"Path '{relativePath}' escapes workspace root.");
        }

        return fullPath;
    }
}
