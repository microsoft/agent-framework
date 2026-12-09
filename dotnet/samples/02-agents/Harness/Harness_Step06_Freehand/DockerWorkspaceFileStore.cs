// Copyright (c) Microsoft. All rights reserved.

using System.Diagnostics;
using System.Globalization;
using System.Text;
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.Tools.Shell;

namespace Harness_Step06_Freehand;

/// <summary>
/// Container-side <see cref="AgentFileStore"/> for <see cref="FileAccessProvider"/> in <see cref="HarnessArm.DefaultHarness"/>.
/// </summary>
/// <remarks>
/// Executes all file reads, writes, listings, and deletes inside the existing <see cref="DockerShellExecutor"/>
/// container via <c>docker exec</c> rather than from the host filesystem. This eliminates host-side
/// parent-directory symlink TOCTOU races, FIFO blocking, and host memory exhaustion by keeping every workspace
/// operation inside Docker's mount namespace, memory, PID, and timeout boundaries.
/// </remarks>
internal sealed class DockerWorkspaceFileStore : AgentFileStore
{
    private static readonly Encoding s_utf8NoBom = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);
    private const string WorkspaceRoot = "/workspace";
    private readonly DockerShellExecutor _shell;
    private readonly int _maxFileBytes;

    public DockerWorkspaceFileStore(DockerShellExecutor shell, int maxFileBytes = 2 * 1024 * 1024)
    {
        ArgumentNullException.ThrowIfNull(shell);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(maxFileBytes);
        this._shell = shell;
        this._maxFileBytes = maxFileBytes;
    }

    /// <inheritdoc />
    public override async Task WriteAsync(string path, string content, CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(content);
        string relPath = ValidateRelativePath(path, allowEmpty: false);
        byte[] payload = s_utf8NoBom.GetBytes(content);
        if (payload.Length > this._maxFileBytes)
        {
            throw new IOException($"Content for '{path}' exceeds maximum allowed size ({this._maxFileBytes:N0} bytes).");
        }

        string pathB64 = Convert.ToBase64String(s_utf8NoBom.GetBytes(relPath));
        string script = $$"""
            set -euo pipefail
            rel="$(printf '%s' '{{pathB64}}' | base64 -d)"
            target="{{WorkspaceRoot}}/$rel"
            real_target="$(realpath -m "$target")"
            case "$real_target" in
              "{{WorkspaceRoot}}"/*) ;;
              *) echo "__AF_ESCAPE__"; exit 2 ;;
            esac
            parent="$(dirname "$target")"
            mkdir -p "$parent"
            real_parent="$(realpath "$parent")"
            case "$real_parent" in
              "{{WorkspaceRoot}}"|"{{WorkspaceRoot}}"/*) ;;
              *) echo "__AF_ESCAPE__"; exit 2 ;;
            esac
            if [ -L "$target" ]; then rm -f "$target"; fi
            if [ -d "$target" ]; then echo "__AF_ISDIR__"; exit 5; fi
            tmp="$(mktemp "$parent/.af-write.XXXXXX")"
            trap 'rm -f "$tmp"' EXIT
            cat > "$tmp"
            mv -fT "$tmp" "$target"
            trap - EXIT
            """;

        var (exitCode, stdout, stderr) = await this.ExecInContainerAsync(script, stdinBytes: payload, maxStdoutBytes: 4096, cancellationToken).ConfigureAwait(false);
        if (exitCode != 0)
        {
            throw new IOException($"Container write failed for '{path}': {stdout.Trim()} {stderr.Trim()}".Trim());
        }
    }

    /// <inheritdoc />
    public override async Task<string?> ReadAsync(string path, CancellationToken cancellationToken = default)
    {
        string relPath = ValidateRelativePath(path, allowEmpty: false);
        string pathB64 = Convert.ToBase64String(s_utf8NoBom.GetBytes(relPath));
        string limitPlusOne = (this._maxFileBytes + 1).ToString(CultureInfo.InvariantCulture);

        string script = $$"""
            set -euo pipefail
            rel="$(printf '%s' '{{pathB64}}' | base64 -d)"
            target="{{WorkspaceRoot}}/$rel"
            if [ ! -e "$target" ] && [ ! -L "$target" ]; then
              echo "__AF_MISSING__"
              exit 0
            fi
            if [ -L "$target" ] || [ ! -f "$target" ]; then
              echo "__AF_NONREGULAR__"
              exit 3
            fi
            real_target="$(realpath "$target")"
            case "$real_target" in
              "{{WorkspaceRoot}}"/*) ;;
              *) echo "__AF_ESCAPE__"; exit 2 ;;
            esac
            tmp="$(mktemp /tmp/.af-read.XXXXXX)"
            trap 'rm -f "$tmp"' EXIT
            head -c {{limitPlusOne}} "$target" > "$tmp"
            size="$(wc -c < "$tmp")"
            if [ "$size" -gt {{this._maxFileBytes.ToString(CultureInfo.InvariantCulture)}} ]; then
              echo "__AF_TOOLARGE__"
              exit 4
            fi
            printf '__AF_B64__:'
            base64 -w 0 "$tmp"
            printf '\n'
            """;

        int maxBase64Stdout = (this._maxFileBytes * 4 / 3) + 4096;
        var (exitCode, stdout, stderr) = await this.ExecInContainerAsync(script, stdinBytes: null, maxBase64Stdout, cancellationToken).ConfigureAwait(false);
        string trimmed = stdout.Trim();
        if (string.Equals(trimmed, "__AF_MISSING__", StringComparison.Ordinal))
        {
            return null;
        }

        if (exitCode != 0)
        {
            throw new IOException($"Container read failed for '{path}': {trimmed} {stderr.Trim()}".Trim());
        }

        const string Prefix = "__AF_B64__:";
        int idx = trimmed.IndexOf(Prefix, StringComparison.Ordinal);
        if (idx < 0)
        {
            throw new IOException($"Unexpected container read output for '{path}'.");
        }

        string b64 = trimmed[(idx + Prefix.Length)..].Trim();
        return s_utf8NoBom.GetString(Convert.FromBase64String(b64));
    }

    /// <inheritdoc />
    public override async Task<bool> DeleteAsync(string path, CancellationToken cancellationToken = default)
    {
        string relPath = ValidateRelativePath(path, allowEmpty: false);
        string pathB64 = Convert.ToBase64String(s_utf8NoBom.GetBytes(relPath));

        string script = $$"""
            set -euo pipefail
            rel="$(printf '%s' '{{pathB64}}' | base64 -d)"
            target="{{WorkspaceRoot}}/$rel"
            if [ ! -e "$target" ] && [ ! -L "$target" ]; then
              echo "__AF_MISSING__"
              exit 0
            fi
            parent="$(dirname "$target")"
            real_parent="$(realpath "$parent")"
            case "$real_parent" in
              "{{WorkspaceRoot}}"|"{{WorkspaceRoot}}"/*) ;;
              *) echo "__AF_ESCAPE__"; exit 2 ;;
            esac
            if [ -L "$target" ] || [ ! -f "$target" ]; then
              echo "__AF_NONREGULAR__"
              exit 3
            fi
            rm -f "$target"
            echo "__AF_DELETED__"
            """;

        var (exitCode, stdout, stderr) = await this.ExecInContainerAsync(script, stdinBytes: null, maxStdoutBytes: 4096, cancellationToken).ConfigureAwait(false);
        string trimmed = stdout.Trim();
        if (string.Equals(trimmed, "__AF_MISSING__", StringComparison.Ordinal))
        {
            return false;
        }

        if (exitCode != 0)
        {
            throw new IOException($"Container delete failed for '{path}': {trimmed} {stderr.Trim()}".Trim());
        }

        return true;
    }

    /// <inheritdoc />
    public override async Task<IReadOnlyList<FileStoreEntry>> ListChildrenAsync(string directory, CancellationToken cancellationToken = default)
    {
        string relDir = ValidateRelativePath(directory, allowEmpty: true);
        string dirB64 = Convert.ToBase64String(s_utf8NoBom.GetBytes(relDir));

        string script = $$"""
            set -euo pipefail
            rel="$(printf '%s' '{{dirB64}}' | base64 -d)"
            target="{{WorkspaceRoot}}${rel:+/$rel}"
            if [ ! -d "$target" ] || [ -L "$target" ]; then
              exit 0
            fi
            real_target="$(realpath "$target")"
            case "$real_target" in
              "{{WorkspaceRoot}}"|"{{WorkspaceRoot}}"/*) ;;
              *) echo "__AF_ESCAPE__"; exit 2 ;;
            esac
            for entry in "$target"/* "$target"/.[!.]* "$target"/..?*; do
              [ -e "$entry" ] || continue
              [ -L "$entry" ] && continue
              name="$(basename "$entry")"
              if [ -d "$entry" ]; then
                printf 'D\t%s\n' "$name"
              elif [ -f "$entry" ]; then
                printf 'F\t%s\n' "$name"
              fi
            done
            """;

        var (exitCode, stdout, stderr) = await this.ExecInContainerAsync(script, stdinBytes: null, maxStdoutBytes: 512 * 1024, cancellationToken).ConfigureAwait(false);
        if (exitCode != 0)
        {
            throw new IOException($"Container list failed for '{directory}': {stdout.Trim()} {stderr.Trim()}".Trim());
        }

        List<FileStoreEntry> dirs = [];
        List<FileStoreEntry> files = [];
        foreach (string trimmed in stdout
            .Split('\n', StringSplitOptions.RemoveEmptyEntries)
            .Select(static line => line.TrimEnd('\r'))
            .Where(static line => line.IndexOf('\t') == 1))
        {
            string name = trimmed[2..];
            if (trimmed[0] == 'D')
            {
                dirs.Add(new FileStoreEntry { Name = name, Type = FileStoreEntry.Directory });
            }
            else if (trimmed[0] == 'F')
            {
                files.Add(new FileStoreEntry { Name = name, Type = FileStoreEntry.File });
            }
        }

        dirs.Sort((a, b) => string.CompareOrdinal(a.Name, b.Name));
        files.Sort((a, b) => string.CompareOrdinal(a.Name, b.Name));
        dirs.AddRange(files);
        return dirs;
    }

    /// <inheritdoc />
    public override async Task<bool> FileExistsAsync(string path, CancellationToken cancellationToken = default)
    {
        string relPath = ValidateRelativePath(path, allowEmpty: false);
        string pathB64 = Convert.ToBase64String(s_utf8NoBom.GetBytes(relPath));

        string script = $$"""
            set -euo pipefail
            rel="$(printf '%s' '{{pathB64}}' | base64 -d)"
            target="{{WorkspaceRoot}}/$rel"
            if [ -f "$target" ] && [ ! -L "$target" ]; then
              real_target="$(realpath "$target")"
              case "$real_target" in
                "{{WorkspaceRoot}}"/*) echo "__AF_EXISTS__" ;;
              esac
            fi
            """;

        var (exitCode, stdout, _) = await this.ExecInContainerAsync(script, stdinBytes: null, maxStdoutBytes: 4096, cancellationToken).ConfigureAwait(false);
        return exitCode == 0 && string.Equals(stdout.Trim(), "__AF_EXISTS__", StringComparison.Ordinal);
    }

    /// <inheritdoc />
    public override async Task CreateDirectoryAsync(string path, CancellationToken cancellationToken = default)
    {
        string relPath = ValidateRelativePath(path, allowEmpty: false);
        string pathB64 = Convert.ToBase64String(s_utf8NoBom.GetBytes(relPath));

        string script = $$"""
            set -euo pipefail
            rel="$(printf '%s' '{{pathB64}}' | base64 -d)"
            target="{{WorkspaceRoot}}/$rel"
            real_target="$(realpath -m "$target")"
            case "$real_target" in
              "{{WorkspaceRoot}}"|"{{WorkspaceRoot}}"/*) ;;
              *) echo "__AF_ESCAPE__"; exit 2 ;;
            esac
            mkdir -p "$target"
            """;

        var (exitCode, stdout, stderr) = await this.ExecInContainerAsync(script, stdinBytes: null, maxStdoutBytes: 4096, cancellationToken).ConfigureAwait(false);
        if (exitCode != 0)
        {
            throw new IOException($"Container mkdir failed for '{path}': {stdout.Trim()} {stderr.Trim()}".Trim());
        }
    }

    private async Task<(int ExitCode, string Stdout, string Stderr)> ExecInContainerAsync(
        string script,
        byte[]? stdinBytes,
        int maxStdoutBytes,
        CancellationToken cancellationToken)
    {
        string normalized = script.Replace("\r\n", "\n", StringComparison.Ordinal);
        ProcessStartInfo psi = new()
        {
            FileName = this._shell.DockerBinaryPath,
            RedirectStandardInput = stdinBytes is not null,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
            CreateNoWindow = true,
        };
        psi.ArgumentList.Add("exec");
        if (stdinBytes is not null)
        {
            psi.ArgumentList.Add("-i");
        }

        psi.ArgumentList.Add(this._shell.ContainerName);
        psi.ArgumentList.Add("timeout");
        psi.ArgumentList.Add("--signal=INT");
        psi.ArgumentList.Add("--kill-after=3");
        psi.ArgumentList.Add("10");
        psi.ArgumentList.Add("bash");
        psi.ArgumentList.Add("--noprofile");
        psi.ArgumentList.Add("--norc");
        psi.ArgumentList.Add("-c");
        psi.ArgumentList.Add(normalized);

        using Process proc = new() { StartInfo = psi };
        if (!proc.Start())
        {
            throw new IOException("Failed to start docker exec for workspace file operation.");
        }

        using CancellationTokenSource timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeoutCts.CancelAfter(TimeSpan.FromSeconds(15));

        if (stdinBytes is not null)
        {
            await proc.StandardInput.BaseStream.WriteAsync(stdinBytes, timeoutCts.Token).ConfigureAwait(false);
            await proc.StandardInput.BaseStream.FlushAsync(timeoutCts.Token).ConfigureAwait(false);
            proc.StandardInput.Close();
        }

        Task<string> stdoutTask = ReadBoundedUtf8Async(proc.StandardOutput.BaseStream, maxStdoutBytes, timeoutCts.Token);
        Task<string> stderrTask = ReadBoundedUtf8Async(proc.StandardError.BaseStream, 16 * 1024, timeoutCts.Token);

        try
        {
            await proc.WaitForExitAsync(timeoutCts.Token).ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
        {
            try { proc.Kill(entireProcessTree: true); } catch (InvalidOperationException) { /* Already exited. */ }
            throw new IOException("Container file operation timed out.");
        }

        string stdout = await stdoutTask.ConfigureAwait(false);
        string stderr = await stderrTask.ConfigureAwait(false);
        return (proc.ExitCode, stdout, stderr);
    }

    private static async Task<string> ReadBoundedUtf8Async(Stream stream, int maxBytes, CancellationToken ct)
    {
        using MemoryStream ms = new();
        byte[] buffer = new byte[8192];
        int total = 0;
        while (true)
        {
            int read = await stream.ReadAsync(buffer, ct).ConfigureAwait(false);
            if (read == 0)
            {
                break;
            }

            if (total < maxBytes)
            {
                int copy = Math.Min(read, maxBytes - total);
                ms.Write(buffer, 0, copy);
                total += copy;
            }
        }

        return s_utf8NoBom.GetString(ms.ToArray());
    }

    private static string ValidateRelativePath(string path, bool allowEmpty)
    {
        if (string.IsNullOrWhiteSpace(path))
        {
            if (allowEmpty)
            {
                return string.Empty;
            }

            throw new ArgumentException("Path cannot be empty.", nameof(path));
        }

        if (path.Contains('\0', StringComparison.Ordinal))
        {
            throw new ArgumentException("Path cannot contain NUL characters.", nameof(path));
        }

        string[] segments = path.Split(['/', '\\'], StringSplitOptions.RemoveEmptyEntries);
        if (segments.Length == 0)
        {
            return allowEmpty ? string.Empty : throw new ArgumentException("Path cannot be empty.", nameof(path));
        }

        foreach (string segment in segments)
        {
            if (string.Equals(segment, "..", StringComparison.Ordinal) || string.Equals(segment, ".", StringComparison.Ordinal))
            {
                throw new InvalidOperationException($"Path segment '{segment}' is not allowed in '{path}'.");
            }
        }

        return string.Join('/', segments);
    }
}
