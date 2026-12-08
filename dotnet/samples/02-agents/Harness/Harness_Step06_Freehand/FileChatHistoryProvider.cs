// Copyright (c) Microsoft. All rights reserved.

using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;

namespace Harness_Step06_Freehand;

/// <summary>
/// A file-backed <see cref="ChatHistoryProvider"/> that stores conversation history as JSON Lines
/// (<c>transcript.jsonl</c>) inside the agent's working directory and reloads it before every model call.
/// </summary>
/// <remarks>
/// Because the file lives inside the writable sandbox workspace, the model can read, prune, or condense
/// its own conversation history with shell commands. If an edit produces malformed JSON or drops a pending
/// tool call whose result is about to be sent, the provider reverts the file to the last known valid
/// snapshot and surfaces a diagnostic note instead of crashing the run.
/// </remarks>
internal sealed class FileChatHistoryProvider : ChatHistoryProvider
{
    // UTF-8 without BOM so POSIX tools (awk, sed, perl, bash) inside the Linux container parse line 1 cleanly.
    private static readonly Encoding s_utf8NoBom = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);
    private const int MaxTranscriptBytes = 16 * 1024 * 1024;

    private readonly string _transcriptPath;
    private readonly string _workspaceRoot;
    private byte[]? _lastWrittenHash;
    private List<string> _lastKnownGoodLines = [];
    private List<ChatMessage> _lastKnownGoodMessages = [];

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

    /// <summary>Gets the number of model edits reverted because of malformed JSON or orphaned pending tool calls.</summary>
    public int RevertedEditCount { get; private set; }

    /// <summary>Gets the number of reverted edits caused by invalid JSON.</summary>
    public int MalformedJsonEditCount { get; private set; }

    /// <summary>Gets the number of reverted edits caused by removing an unresolved pending tool call.</summary>
    public int OrphanedToolCallEditCount { get; private set; }

    /// <summary>Gets and clears the most recent edit diagnostic note, if any.</summary>
    public string? ConsumeDiagnostic()
    {
        string? note = this._pendingDiagnostic;
        this._pendingDiagnostic = null;
        return note;
    }

    private string? _pendingDiagnostic;

    /// <inheritdoc />
    protected override async ValueTask<IEnumerable<ChatMessage>> ProvideChatHistoryAsync(
        InvokingContext context,
        CancellationToken cancellationToken = default)
    {
        // Reject symlinks/reparse points so commands inside the container cannot redirect host reads or overwrites
        // outside the workspace.
        if (IsSymlinkOrReparsePoint(this._workspaceRoot))
        {
            throw new InvalidOperationException("Workspace directory cannot be a symbolic link or reparse point.");
        }

        if (IsSymlinkOrReparsePoint(this._transcriptPath))
        {
            this.ModelEditCount++;
            this.RevertedEditCount++;
            this.MalformedJsonEditCount++;
            this._pendingDiagnostic = "[transcript edit reverted: transcript.jsonl cannot be a symbolic link.]";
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
                this.OrphanedToolCallEditCount++;
                this._pendingDiagnostic =
                    "[transcript edit reverted: transcript.jsonl was deleted. Keep the file and preserve unresolved tool calls.]";
                await this.RestoreLastKnownGoodAsync(cancellationToken).ConfigureAwait(false);
                return this._lastKnownGoodMessages;
            }

            return [];
        }

        byte[]? rawBytes = await TryReadBoundedBytesAsync(this._transcriptPath, MaxTranscriptBytes, cancellationToken).ConfigureAwait(false);
        if (rawBytes is null)
        {
            this.ModelEditCount++;
            this.RevertedEditCount++;
            this.MalformedJsonEditCount++;
            this._pendingDiagnostic = $"[transcript edit reverted: transcript.jsonl exceeded maximum size ({MaxTranscriptBytes:N0} bytes).]";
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
                this.MalformedJsonEditCount++;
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
            this.OrphanedToolCallEditCount++;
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

        List<string> appendedLines = [];
        foreach (ChatMessage message in newMessages)
        {
            appendedLines.Add(JsonSerializer.Serialize(message, AgentAbstractionsJsonUtilities.DefaultOptions));
        }

        // Re-serialize known-good lines + newly persisted lines and replace atomically via a temp file.
        // Atomic rename replaces a symlink entry itself rather than following it to a host target, and
        // guarantees every line is terminated by '\n' even if a prior model edit omitted the final newline.
        this._lastKnownGoodLines.AddRange(appendedLines);
        this._lastKnownGoodMessages.AddRange(newMessages);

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
        string tempPath = Path.Combine(this._workspaceRoot, $".transcript.{Guid.NewGuid():N}.tmp");
        try
        {
            await using (FileStream fs = new(tempPath, FileMode.CreateNew, FileAccess.Write, FileShare.None, bufferSize: 4096, useAsync: true))
            {
                await fs.WriteAsync(payload, cancellationToken).ConfigureAwait(false);
                await fs.FlushAsync(cancellationToken).ConfigureAwait(false);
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

    private static async Task<byte[]?> TryReadBoundedBytesAsync(string path, int maxBytes, CancellationToken cancellationToken)
    {
        await using FileStream fs = new(path, FileMode.Open, FileAccess.Read, FileShare.Read, bufferSize: 8192, useAsync: true);
        using MemoryStream ms = new();
        byte[] buffer = new byte[8192];
        int totalRead = 0;

        while (true)
        {
            int toRead = Math.Min(buffer.Length, maxBytes - totalRead + 1);
            int read = await fs.ReadAsync(buffer.AsMemory(0, toRead), cancellationToken).ConfigureAwait(false);
            if (read == 0)
            {
                return ms.ToArray();
            }

            totalRead += read;
            if (totalRead > maxBytes)
            {
                return null;
            }

            ms.Write(buffer, 0, read);
        }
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

            // Any non-tool message arriving while earlier tool calls are still unresolved breaks API ordering.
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
                openCallIds.Add(callId);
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
}
