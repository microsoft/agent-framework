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

    private readonly string _transcriptPath;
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
        this._transcriptPath = transcriptPath;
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
        if (!File.Exists(this._transcriptPath))
        {
            return [];
        }

        byte[] rawBytes = await File.ReadAllBytesAsync(this._transcriptPath, cancellationToken).ConfigureAwait(false);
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
            foreach (string rawLine in rawLines)
            {
                string trimmed = rawLine.Trim();
                if (trimmed.Length == 0)
                {
                    continue;
                }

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

        // Verify that any pending FunctionResultContent in the incoming request still has its matching
        // FunctionCallContent in the transcript. Removing an unresolved call causes a 400 API error.
        HashSet<string> pendingResultCallIds = CollectFunctionResultCallIds(context.RequestMessages);
        if (pendingResultCallIds.Count > 0)
        {
            HashSet<string> presentCallIds = CollectFunctionCallIds(parsedMessages);
            foreach (string requiredId in pendingResultCallIds)
            {
                if (!presentCallIds.Contains(requiredId))
                {
                    this.RevertedEditCount++;
                    this.OrphanedToolCallEditCount++;
                    this._pendingDiagnostic =
                        "[transcript edit reverted: edit removed an unresolved tool call whose result is pending. " +
                        "Preserve unresolved tool calls and both sides of any retained call/result pair.]";
                    await this.RestoreLastKnownGoodAsync(cancellationToken).ConfigureAwait(false);
                    return this._lastKnownGoodMessages;
                }
            }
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

        string? parentDir = Path.GetDirectoryName(this._transcriptPath);
        if (!string.IsNullOrEmpty(parentDir))
        {
            Directory.CreateDirectory(parentDir);
        }

        StringBuilder sb = new();
        List<string> appendedLines = [];
        foreach (ChatMessage message in newMessages)
        {
            string json = JsonSerializer.Serialize(message, AgentAbstractionsJsonUtilities.DefaultOptions);
            appendedLines.Add(json);
            sb.Append(json).Append('\n');
        }

        // Append rather than rewrite so any edits the model made to prior lines stay intact.
        await File.AppendAllTextAsync(this._transcriptPath, sb.ToString(), s_utf8NoBom, cancellationToken).ConfigureAwait(false);

        this._lastKnownGoodLines.AddRange(appendedLines);
        this._lastKnownGoodMessages.AddRange(newMessages);

        byte[] updatedBytes = await File.ReadAllBytesAsync(this._transcriptPath, cancellationToken).ConfigureAwait(false);
        this._lastWrittenHash = SHA256.HashData(updatedBytes);
    }

    private async Task RestoreLastKnownGoodAsync(CancellationToken cancellationToken)
    {
        StringBuilder sb = new();
        foreach (string line in this._lastKnownGoodLines)
        {
            sb.Append(line).Append('\n');
        }

        await File.WriteAllTextAsync(this._transcriptPath, sb.ToString(), s_utf8NoBom, cancellationToken).ConfigureAwait(false);
        byte[] restoredBytes = await File.ReadAllBytesAsync(this._transcriptPath, cancellationToken).ConfigureAwait(false);
        this._lastWrittenHash = SHA256.HashData(restoredBytes);
    }

    private static HashSet<string> CollectFunctionResultCallIds(IEnumerable<ChatMessage>? messages)
    {
        HashSet<string> ids = new(StringComparer.Ordinal);
        if (messages is null)
        {
            return ids;
        }

        foreach (ChatMessage message in messages)
        {
            foreach (AIContent content in message.Contents)
            {
                if (content is FunctionResultContent result && !string.IsNullOrEmpty(result.CallId))
                {
                    ids.Add(result.CallId);
                }
            }
        }

        return ids;
    }

    private static HashSet<string> CollectFunctionCallIds(IEnumerable<ChatMessage> messages)
    {
        HashSet<string> ids = new(StringComparer.Ordinal);
        foreach (ChatMessage message in messages)
        {
            foreach (AIContent content in message.Contents)
            {
                if (content is FunctionCallContent call && !string.IsNullOrEmpty(call.CallId))
                {
                    ids.Add(call.CallId);
                }
            }
        }

        return ids;
    }
}
