// Copyright (c) Microsoft. All rights reserved.

using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;
using Microsoft.Win32.SafeHandles;

namespace Harness_Step06_Freehand;

/// <summary>
/// A file-backed <see cref="ChatHistoryProvider"/> that stores conversation history as JSON Lines
/// (<c>transcript.jsonl</c>) inside the agent's working directory and reloads it before every model call.
/// </summary>
/// <remarks>
/// Because the file lives inside the writable sandbox workspace, the model can read, prune, or condense
/// its own conversation history with shell commands. If an edit produces malformed JSON, deletes the file,
/// breaks tool-call/result pairing, or substitutes a symlink/non-regular file, the provider reverts the file
/// to the last known valid snapshot and appends a diagnostic note for the immediate next model call.
/// </remarks>
internal sealed partial class FileChatHistoryProvider : ChatHistoryProvider
{
    // UTF-8 without BOM so POSIX tools inside the Linux container parse line 1 cleanly.
    private static readonly Encoding s_utf8NoBom = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);
    private const int MaxTranscriptBytes = 16 * 1024 * 1024;
    private const uint WinFileTypeDisk = 1;
    private const int SeekCur = 1;

    private readonly string _transcriptPath;
    private readonly string _workspaceRoot;
    private byte[]? _lastWrittenHash;
    private List<string> _lastKnownGoodLines = [];
    private List<ChatMessage> _lastKnownGoodMessages = [];
    private string? _pendingDiagnostic;

    /// <summary>
    /// Initializes a new instance of the <see cref="FileChatHistoryProvider"/> class.
    /// </summary>
    /// <param name="transcriptPath">Absolute path to the JSON Lines transcript file.</param>
    public FileChatHistoryProvider(string transcriptPath)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(transcriptPath);
        this._transcriptPath = Path.GetFullPath(transcriptPath);
        this._workspaceRoot = Path.GetDirectoryName(this._transcriptPath)
            ?? throw new ArgumentException("Transcript path must include a directory.", nameof(transcriptPath));
    }

    /// <summary>Gets the number of times the transcript on disk changed between turns (model edits).</summary>
    public int ModelEditCount { get; private set; }

    /// <summary>Gets the number of model edits reverted because of invalid JSON, deletion, or broken tool-call pairing.</summary>
    public int RevertedEditCount { get; private set; }

    /// <inheritdoc />
    protected override async ValueTask<IEnumerable<ChatMessage>> InvokingCoreAsync(
        InvokingContext context,
        CancellationToken cancellationToken = default)
    {
        IEnumerable<ChatMessage> messages = await base.InvokingCoreAsync(context, cancellationToken).ConfigureAwait(false);
        string? diagnostic = this._pendingDiagnostic;
        this._pendingDiagnostic = null;
        if (diagnostic is null)
        {
            return messages;
        }

        // Append the edit-rejection warning AFTER context.RequestMessages (preserving pending tool call/result
        // adjacency) and stamp it as ChatHistory so StoreChatHistoryAsync does not persist it.
        ChatMessage warning = new ChatMessage(ChatRole.User, diagnostic)
            .WithAgentRequestMessageSource(AgentRequestMessageSourceType.ChatHistory, this.GetType().FullName!);
        return messages.Append(warning);
    }

    /// <inheritdoc />
    protected override async ValueTask<IEnumerable<ChatMessage>> ProvideChatHistoryAsync(
        InvokingContext context,
        CancellationToken cancellationToken = default)
    {
        if (IsSymlinkOrReparsePoint(this._workspaceRoot))
        {
            throw new InvalidOperationException("Workspace directory cannot be a symbolic link or reparse point.");
        }

        if (IsSymlinkOrReparsePoint(this._transcriptPath))
        {
            this.ModelEditCount++;
            this.RevertedEditCount++;
            this._pendingDiagnostic = "[transcript edit reverted: transcript.jsonl cannot be a symbolic link.]";
            await this.RestoreLastKnownGoodAsync(cancellationToken).ConfigureAwait(false);
            return this._lastKnownGoodMessages;
        }

        if (Directory.Exists(this._transcriptPath))
        {
            this.ModelEditCount++;
            this.RevertedEditCount++;
            this._pendingDiagnostic = "[transcript edit reverted: transcript.jsonl cannot be a directory.]";
            await this.RestoreLastKnownGoodAsync(cancellationToken).ConfigureAwait(false);
            return this._lastKnownGoodMessages;
        }

        if (!File.Exists(this._transcriptPath))
        {
            // If a previously persisted transcript was deleted during a tool call, restore the last known valid
            // snapshot so any pending tool result still has its matching assistant tool call.
            if (this._lastWrittenHash is not null)
            {
                this.ModelEditCount++;
                this.RevertedEditCount++;
                this._pendingDiagnostic =
                    "[transcript edit reverted: transcript.jsonl was deleted. Keep the file and preserve unresolved tool calls.]";
                await this.RestoreLastKnownGoodAsync(cancellationToken).ConfigureAwait(false);
                return this._lastKnownGoodMessages;
            }

            return [];
        }

        if (!TryReadBoundedRegularFile(this._transcriptPath, MaxTranscriptBytes, out byte[] rawBytes, out string readError))
        {
            this.ModelEditCount++;
            this.RevertedEditCount++;
            this._pendingDiagnostic = $"[transcript edit reverted: {readError}]";
            await this.RestoreLastKnownGoodAsync(cancellationToken).ConfigureAwait(false);
            return this._lastKnownGoodMessages;
        }

        byte[] currentHash = SHA256.HashData(rawBytes);
        bool editedByModel = this._lastWrittenHash is not null && !currentHash.AsSpan().SequenceEqual(this._lastWrittenHash);
        if (editedByModel)
        {
            this.ModelEditCount++;
        }

        string text = s_utf8NoBom.GetString(rawBytes);
        string[] rawLines = text.Split('\n');
        List<string> nonEmptyLines = [];
        List<ChatMessage> parsedMessages = [];

        try
        {
            foreach (string trimmed in rawLines.Select(rawLine => rawLine.Trim()).Where(line => line.Length > 0))
            {
                ChatMessage? message = JsonSerializer.Deserialize<ChatMessage>(trimmed, AgentAbstractionsJsonUtilities.DefaultOptions);
                if (message is null)
                {
                    throw new JsonException("Deserialized null ChatMessage.");
                }

                nonEmptyLines.Add(trimmed);
                parsedMessages.Add(message);
            }
        }
        catch (JsonException ex)
        {
            if (editedByModel)
            {
                this.RevertedEditCount++;
                this._pendingDiagnostic = $"[transcript edit reverted: invalid JSON ({ex.Message}). Keep one valid JSON object per line.]";
                await this.RestoreLastKnownGoodAsync(cancellationToken).ConfigureAwait(false);
                return this._lastKnownGoodMessages;
            }

            throw;
        }

        // Validate ordered call/result pairing across both the edited transcript and incoming request messages
        // so neither older edits nor pending tool results can produce unmatched tool messages at the API.
        if (editedByModel && !TryValidateToolCallPairing(parsedMessages, context.RequestMessages, out string? pairingError))
        {
            this.RevertedEditCount++;
            this._pendingDiagnostic =
                $"[transcript edit reverted: {pairingError} Preserve unresolved tool calls and both sides of every retained call/result pair.]";
            await this.RestoreLastKnownGoodAsync(cancellationToken).ConfigureAwait(false);
            return this._lastKnownGoodMessages;
        }

        this._lastKnownGoodLines = nonEmptyLines;
        this._lastKnownGoodMessages = parsedMessages;
        return parsedMessages;
    }

    /// <inheritdoc />
    protected override async ValueTask StoreChatHistoryAsync(
        InvokedContext context,
        CancellationToken cancellationToken = default)
    {
        List<ChatMessage> newMessages = [];
        if (context.RequestMessages is not null)
        {
            newMessages.AddRange(context.RequestMessages);
        }

        if (context.ResponseMessages is not null)
        {
            newMessages.AddRange(context.ResponseMessages);
        }

        if (newMessages.Count == 0)
        {
            return;
        }

        if (IsSymlinkOrReparsePoint(this._workspaceRoot))
        {
            throw new InvalidOperationException("Workspace directory cannot be a symbolic link or reparse point.");
        }

        Directory.CreateDirectory(this._workspaceRoot);

        foreach (ChatMessage message in newMessages)
        {
            this._lastKnownGoodLines.Add(JsonSerializer.Serialize(message, AgentAbstractionsJsonUtilities.DefaultOptions));
        }

        this._lastKnownGoodMessages.AddRange(newMessages);

        // Replace via atomic temp-file move so a symlink cannot redirect writes outside the workspace
        // and missing trailing newlines from a prior model edit cannot corrupt subsequent lines.
        await this.WriteLinesAtomicallyAsync(this._lastKnownGoodLines, cancellationToken).ConfigureAwait(false);
    }

    private Task RestoreLastKnownGoodAsync(CancellationToken cancellationToken) =>
        this.WriteLinesAtomicallyAsync(this._lastKnownGoodLines, cancellationToken);

    private async Task WriteLinesAtomicallyAsync(IReadOnlyList<string> lines, CancellationToken cancellationToken)
    {
        Directory.CreateDirectory(this._workspaceRoot);

        StringBuilder sb = new();
        foreach (string line in lines)
        {
            sb.Append(line).Append('\n');
        }

        byte[] payload = s_utf8NoBom.GetBytes(sb.ToString());
        string tempPath = Path.Join(this._workspaceRoot, $".transcript.{Guid.NewGuid():N}.tmp");
        try
        {
            await using (FileStream fs = new(tempPath, FileMode.CreateNew, FileAccess.Write, FileShare.None, bufferSize: 4096, useAsync: true))
            {
                await fs.WriteAsync(payload, cancellationToken).ConfigureAwait(false);
                await fs.FlushAsync(cancellationToken).ConfigureAwait(false);
            }

            // File.Move cannot overwrite an existing directory (or directory symlink). Remove a directory symlink
            // itself or quarantine an unexpected real directory aside before restoring the transcript file.
            if (Directory.Exists(this._transcriptPath))
            {
                if (IsSymlinkOrReparsePoint(this._transcriptPath))
                {
                    Directory.Delete(this._transcriptPath, recursive: false);
                }
                else
                {
                    string quarantinePath = Path.Join(this._workspaceRoot, $".transcript.unexpected-dir.{Guid.NewGuid():N}");
                    Directory.Move(this._transcriptPath, quarantinePath);
                }
            }

            File.Move(tempPath, this._transcriptPath, overwrite: true);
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
                // Best-effort temp file cleanup.
            }
            catch (UnauthorizedAccessException)
            {
                // Best-effort temp file cleanup.
            }

            throw;
        }

        this._lastWrittenHash = SHA256.HashData(payload);
    }

    private static bool TryValidateToolCallPairing(
        IReadOnlyList<ChatMessage> transcriptMessages,
        IEnumerable<ChatMessage>? incomingMessages,
        out string? error)
    {
        HashSet<string> openCallIds = new(StringComparer.Ordinal);
        IEnumerable<ChatMessage> combined = incomingMessages is null
            ? transcriptMessages
            : transcriptMessages.Concat(incomingMessages);

        foreach (ChatMessage message in combined)
        {
            List<string> callIds = message.Contents
                .OfType<FunctionCallContent>()
                .Select(c => c.CallId)
                .Where(id => !string.IsNullOrEmpty(id))
                .ToList()!;

            List<string> resultIds = message.Contents
                .OfType<FunctionResultContent>()
                .Select(r => r.CallId)
                .Where(id => !string.IsNullOrEmpty(id))
                .ToList()!;

            if (resultIds.Count == 0 && openCallIds.Count > 0)
            {
                error = $"unmatched tool call(s) ({string.Join(", ", openCallIds)}) before next message.";
                return false;
            }

            foreach (string resultId in resultIds)
            {
                if (!openCallIds.Remove(resultId))
                {
                    error = $"orphaned tool result '{resultId}' with no matching prior tool call.";
                    return false;
                }
            }

            foreach (string callId in callIds)
            {
                if (!openCallIds.Add(callId))
                {
                    error = $"duplicate unresolved tool call ID '{callId}'.";
                    return false;
                }
            }
        }

        if (openCallIds.Count > 0)
        {
            error = $"unresolved tool call(s) ({string.Join(", ", openCallIds)}) without matching tool results.";
            return false;
        }

        error = null;
        return true;
    }

    private static bool IsSymlinkOrReparsePoint(string path)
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

    private static bool TryReadBoundedRegularFile(string path, int maxBytes, out byte[] bytes, out string error)
    {
        bytes = [];
        if (!TryOpenRegularFileRead(path, out FileStream? fs, out error) || fs is null)
        {
            return false;
        }

        using (fs)
        using (MemoryStream ms = new())
        {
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
                    error = $"transcript.jsonl exceeds maximum allowed size ({maxBytes:N0} bytes).";
                    return false;
                }

                ms.Write(buffer, 0, read);
            }
        }
    }

    private static bool TryOpenRegularFileRead(string path, out FileStream? stream, out string error)
    {
        stream = null;
        error = string.Empty;

        if (IsSymlinkOrReparsePoint(path))
        {
            error = "transcript.jsonl cannot be a symbolic link or reparse point.";
            return false;
        }

        if (Directory.Exists(path))
        {
            error = "transcript.jsonl cannot be a directory.";
            return false;
        }

        if (OperatingSystem.IsWindows())
        {
            try
            {
                FileAttributes attrs = File.GetAttributes(path);
                if ((attrs & (FileAttributes.ReparsePoint | FileAttributes.Device | FileAttributes.Directory)) != 0)
                {
                    error = "transcript.jsonl must be a regular file.";
                    return false;
                }

                SafeFileHandle handle = File.OpenHandle(path, FileMode.Open, FileAccess.Read, FileShare.Read, FileOptions.None);
                if (GetFileType(handle) != WinFileTypeDisk)
                {
                    handle.Dispose();
                    error = "transcript.jsonl must be a regular file.";
                    return false;
                }

                stream = new FileStream(handle, FileAccess.Read);
                return true;
            }
            catch (IOException ex)
            {
                error = $"failed to open transcript.jsonl ({ex.Message}).";
                return false;
            }
            catch (UnauthorizedAccessException ex)
            {
                error = $"access denied opening transcript.jsonl ({ex.Message}).";
                return false;
            }
        }

        if (OperatingSystem.IsLinux() || OperatingSystem.IsMacOS())
        {
            int fd = PosixOpen(path, GetPosixOpenNoFollowNonBlockFlags());
            if (fd < 0)
            {
                int errno = Marshal.GetLastPInvokeError();
                error = $"rejected or unreadable transcript.jsonl (errno={errno}).";
                return false;
            }

            // FIFOs/named pipes and sockets return -1 (ESPIPE) on lseek; reject them without blocking.
            if (PosixLseek(fd, 0, SeekCur) < 0)
            {
                _ = PosixClose(fd);
                error = "transcript.jsonl cannot be a FIFO, pipe, or socket.";
                return false;
            }

            SafeFileHandle handle = new(fd, ownsHandle: true);
            stream = new FileStream(handle, FileAccess.Read);
            return true;
        }

        error = "unsupported operating system for safe transcript verification.";
        return false;
    }

    private static int GetPosixOpenNoFollowNonBlockFlags()
    {
        if (OperatingSystem.IsMacOS())
        {
            // macOS: O_RDONLY (0) | O_NONBLOCK (0x0004) | O_NOFOLLOW (0x0100).
            return 0x0004 | 0x0100;
        }

        // Linux: O_RDONLY (0) | O_NONBLOCK (0x0800) | O_NOFOLLOW (0x8000 on Arm/Arm64 per arch/arm64/include/uapi/asm/fcntl.h, 0x20000 on x64).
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
