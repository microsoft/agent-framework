// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Linq;
using System.Text;
using System.Text.Json;
using Microsoft.Extensions.AI;
using Microsoft.ML.Tokenizers;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Compaction;

/// <summary>
/// A collection of <see cref="CompactionMessageGroup"/> instances and derived metrics based on a flat list of <see cref="ChatMessage"/> objects.
/// </summary>
/// <remarks>
/// <see cref="CompactionMessageIndex"/> provides structural grouping of messages into logical <see cref="CompactionMessageGroup"/> units.  Individual
/// groups can be marked as excluded without being removed, allowing compaction strategies to toggle visibility while preserving
/// the full history for diagnostics or storage.  Metrics are provided both including and excluding excluded groups,
/// allowing strategies to make informed decisions based on the impact of potential exclusions.
/// </remarks>
[Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
public sealed class CompactionMessageIndex
{
    private int _currentTurn;
    private ChatMessage? _lastProcessedMessage;
    private Dictionary<FunctionResultContent, List<string>>? _evaluatedReductionStages;

    /// <summary>
    /// Gets the list of message groups in this collection.
    /// </summary>
    public IList<CompactionMessageGroup> Groups { get; }

    /// <summary>
    /// Gets the tokenizer used for computing token counts, or <see langword="null"/> if token counts are estimated.
    /// </summary>
    public Tokenizer? Tokenizer { get; }

    /// <summary>
    /// Initializes a new instance of the <see cref="CompactionMessageIndex"/> class with the specified groups.
    /// </summary>
    /// <param name="groups">The message groups.</param>
    /// <param name="tokenizer">An optional tokenizer retained for computing token counts when adding new groups.</param>
    public CompactionMessageIndex(IList<CompactionMessageGroup> groups, Tokenizer? tokenizer = null)
    {
        this.Groups = Throw.IfNull(groups, nameof(groups));
        this.Tokenizer = tokenizer;

        // Restore turn counter and last processed message from the groups.
        // Only raw (non-derived, non-Summary) groups correspond to input messages passed to Update();
        // skipping derived replacements prevents Update() from failing to locate the last raw message
        // and triggering a full index rebuild.
        for (int index = groups.Count - 1; index >= 0; --index)
        {
            if (this._lastProcessedMessage is null && IsRawGroup(this.Groups[index]) && this.Groups[index].Messages.Count > 0)
            {
                IReadOnlyList<ChatMessage> groupMessages = this.Groups[index].Messages;
                this._lastProcessedMessage = groupMessages[^1];
            }

            if (this.Groups[index].TurnIndex.HasValue)
            {
                this._currentTurn = this.Groups[index].TurnIndex!.Value;

                // Both values restored — no need to keep scanning
                if (this._lastProcessedMessage is not null)
                {
                    break;
                }
            }
        }
    }

    /// <summary>
    /// Creates a <see cref="CompactionMessageIndex"/> from a flat list of <see cref="ChatMessage"/> instances.
    /// </summary>
    /// <param name="messages">The messages to group.</param>
    /// <param name="tokenizer">
    /// An optional <see cref="Tokenizer"/> for computing token counts on each group.
    /// When <see langword="null"/>, token counts are estimated as <c>ByteCount / 4</c>.
    /// </param>
    /// <returns>A new <see cref="CompactionMessageIndex"/> with messages organized into logical groups.</returns>
    /// <remarks>
    /// The grouping algorithm:
    /// <list type="bullet">
    /// <item><description>System messages become <see cref="CompactionGroupKind.System"/> groups.</description></item>
    /// <item><description>User messages become <see cref="CompactionGroupKind.User"/> groups.</description></item>
    /// <item><description>Assistant messages with tool calls, followed by their corresponding tool result messages, become <see cref="CompactionGroupKind.ToolCall"/> groups.</description></item>
    /// <item><description>Assistant messages marked with <see cref="CompactionMessageGroup.SummaryPropertyKey"/> become <see cref="CompactionGroupKind.Summary"/> groups.</description></item>
    /// <item><description>Assistant messages without tool calls become <see cref="CompactionGroupKind.AssistantText"/> groups.</description></item>
    /// </list>
    /// </remarks>
    internal static CompactionMessageIndex Create(IList<ChatMessage> messages, Tokenizer? tokenizer = null)
    {
        CompactionMessageIndex instance = new([], tokenizer);
        instance.AppendFromMessages(messages, 0);
        return instance;
    }

    /// <summary>
    /// Incrementally updates the groups with new messages from the conversation.
    /// </summary>
    /// <param name="allMessages">
    /// The full list of messages for the conversation. This must be the same list (or a replacement with the same
    /// prefix) that was used to create or last update this instance.
    /// </param>
    /// <remarks>
    /// <para>
    /// Uses equality on the last processed message to detect changes.  Only the messages after that position are
    /// processed and appended as new groups. Existing groups and their compaction state (exclusions) are preserved.
    /// </para>
    /// <para>
    /// If the last processed message is not found (e.g., the message list was replaced entirely
    /// or a sliding window shifted past it), all groups are cleared and rebuilt from scratch.
    /// </para>
    /// <para>
    /// If the last message in <paramref name="allMessages"/> matches the last
    /// processed message, no work is performed.
    /// </para>
    /// </remarks>
    internal void Update(IList<ChatMessage> allMessages)
    {
        if (allMessages.Count == 0)
        {
            this.Groups.Clear();
            this._currentTurn = 0;
            this._lastProcessedMessage = null;
            return;
        }

        // If the last message is unchanged and the list hasn't shrunk, there is nothing new to process.
        if (this._lastProcessedMessage is not null &&
            allMessages.Count >= this.RawMessageCount &&
            allMessages[allMessages.Count - 1].ContentEquals(this._lastProcessedMessage))
        {
            return;
        }

        // Walk backwards to locate where we left off.
        int foundIndex = -1;
        if (this._lastProcessedMessage is not null)
        {
            for (int i = allMessages.Count - 1; i >= 0; --i)
            {
                if (allMessages[i].ContentEquals(this._lastProcessedMessage))
                {
                    foundIndex = i;
                    break;
                }
            }
        }

        if (foundIndex < 0)
        {
            // Last processed message not found — total rebuild.
            this.Groups.Clear();
            this._currentTurn = 0;
            this.AppendFromMessages(allMessages, 0);
            return;
        }

        // Guard against a sliding window that removed messages from the front:
        // the number of messages up to (and including) the found position must
        // match the number of messages already represented by existing groups.
        if (foundIndex + 1 < this.RawMessageCount)
        {
            // Front of the message list was trimmed — rebuild.
            this.Groups.Clear();
            this._currentTurn = 0;
            this.AppendFromMessages(allMessages, 0);
            return;
        }

        // Process only the delta messages.
        this.AppendFromMessages(allMessages, foundIndex + 1);
    }

    private void AppendFromMessages(IList<ChatMessage> messages, int startIndex)
    {
        int index = startIndex;

        // If a previous invocation ended on an assistant tool-call message (or a reduced partial
        // parallel tool-call exchange) and the appended delta starts with tool result(s) or
        // continuation reasoning (not preceding a new tool call), merge them into the trailing raw
        // ToolCall group and, when present, its active derived ToolCall replacement so late results
        // are not orphaned.
        if (index < messages.Count &&
            IsToolCallContinuationStart(messages, index) &&
            this.TryFindTrailingOpenToolCallGroups(out int rawToolGroupIndex, out int activeDerivedToolGroupIndex))
        {
            List<ChatMessage> deltaMessages = [];
            while (index < messages.Count &&
                   (messages[index].Role == ChatRole.Tool ||
                    (messages[index].Role == ChatRole.Assistant && HasOnlyReasoning(messages[index]) && !PrecedesToolCall(messages, index))))
            {
                deltaMessages.Add(messages[index]);
                index++;
            }

            CompactionMessageGroup existingRawGroup = this.Groups[rawToolGroupIndex];
            List<ChatMessage> mergedRawMessages = [.. existingRawGroup.Messages, .. deltaMessages];
            CompactionMessageGroup updatedRawGroup = CreateGroup(
                CompactionGroupKind.ToolCall,
                mergedRawMessages,
                this.Tokenizer,
                existingRawGroup.TurnIndex);
            updatedRawGroup.IsExcluded = existingRawGroup.IsExcluded;
            updatedRawGroup.ExcludeReason = existingRawGroup.ExcludeReason;
            this.Groups[rawToolGroupIndex] = updatedRawGroup;

            if (activeDerivedToolGroupIndex >= 0)
            {
                CompactionMessageGroup existingDerivedGroup = this.Groups[activeDerivedToolGroupIndex];
                List<ChatMessage> mergedDerivedMessages = [.. existingDerivedGroup.Messages];
                for (int d = 0; d < deltaMessages.Count; d++)
                {
                    ChatMessage deltaClone = deltaMessages[d].Clone();
                    deltaClone.AdditionalProperties = deltaMessages[d].AdditionalProperties?.Clone();
                    mergedDerivedMessages.Add(deltaClone);
                }

                this.Groups[activeDerivedToolGroupIndex] = CreateGroup(
                    CompactionGroupKind.ToolCall,
                    mergedDerivedMessages,
                    this.Tokenizer,
                    existingDerivedGroup.TurnIndex,
                    isDerived: true);
            }
        }

        while (index < messages.Count)
        {
            ChatMessage message = messages[index];

            if (message.Role == ChatRole.System)
            {
                // System messages are not part of any turn
                this.Groups.Add(CreateGroup(CompactionGroupKind.System, [message], this.Tokenizer, turnIndex: null));
                index++;
            }
            else if (message.Role == ChatRole.User)
            {
                this._currentTurn++;
                this.Groups.Add(CreateGroup(CompactionGroupKind.User, [message], this.Tokenizer, this._currentTurn));
                index++;
            }
            else if (message.Role == ChatRole.Assistant && HasToolCalls(message))
            {
                List<ChatMessage> groupMessages = [message];
                index++;

                // Collect all subsequent tool result messages and reasoning-only assistant messages
                while (index < messages.Count &&
                       (messages[index].Role == ChatRole.Tool ||
                        (messages[index].Role == ChatRole.Assistant && HasOnlyReasoning(messages[index]))))
                {
                    groupMessages.Add(messages[index]);
                    index++;
                }

                this.Groups.Add(CreateGroup(CompactionGroupKind.ToolCall, groupMessages, this.Tokenizer, this._currentTurn));
            }
            else if (message.Role == ChatRole.Assistant && IsSummaryMessage(message))
            {
                this.Groups.Add(CreateGroup(CompactionGroupKind.Summary, [message], this.Tokenizer, this._currentTurn));
                index++;
            }
            else if (message.Role == ChatRole.Assistant && HasOnlyReasoning(message))
            {
                // Reasoning-only assistant messages that precede a tool-call assistant message
                // are part of the same atomic tool-call group. Look ahead past consecutive
                // reasoning messages to find a possible tool-call message.
                int lookahead = index + 1;
                while (lookahead < messages.Count &&
                       messages[lookahead].Role == ChatRole.Assistant &&
                       HasOnlyReasoning(messages[lookahead]))
                {
                    lookahead++;
                }

                if (lookahead < messages.Count && messages[lookahead].Role == ChatRole.Assistant && HasToolCalls(messages[lookahead]))
                {
                    // Group all reasoning messages + the tool-call message together
                    List<ChatMessage> groupMessages = [];
                    for (int j = index; j <= lookahead; j++)
                    {
                        groupMessages.Add(messages[j]);
                    }

                    index = lookahead + 1;

                    // Collect all subsequent tool result messages and reasoning-only assistant messages
                    while (index < messages.Count &&
                           (messages[index].Role == ChatRole.Tool ||
                            (messages[index].Role == ChatRole.Assistant && HasOnlyReasoning(messages[index]))))
                    {
                        groupMessages.Add(messages[index]);
                        index++;
                    }

                    this.Groups.Add(CreateGroup(CompactionGroupKind.ToolCall, groupMessages, this.Tokenizer, this._currentTurn));
                }
                else
                {
                    this.Groups.Add(CreateGroup(CompactionGroupKind.AssistantText, [message], this.Tokenizer, this._currentTurn));
                    index++;
                }
            }
            else
            {
                this.Groups.Add(CreateGroup(CompactionGroupKind.AssistantText, [message], this.Tokenizer, this._currentTurn));
                index++;
            }
        }

        if (messages.Count > 0)
        {
            this._lastProcessedMessage = messages[^1];
        }
    }

    /// <summary>
    /// Creates a new <see cref="CompactionMessageGroup"/> with byte and token counts computed using this collection's
    /// <see cref="Tokenizer"/>, and adds it to the <see cref="Groups"/> list at the specified index.
    /// </summary>
    /// <param name="index">The zero-based index at which the group should be inserted.</param>
    /// <param name="kind">The kind of message group.</param>
    /// <param name="messages">The messages in the group.</param>
    /// <param name="turnIndex">The optional turn index to assign to the new group.</param>
    /// <returns>The newly created <see cref="CompactionMessageGroup"/>.</returns>
    public CompactionMessageGroup InsertGroup(int index, CompactionGroupKind kind, IReadOnlyList<ChatMessage> messages, int? turnIndex = null)
    {
        Throw.IfNull(messages);

        // Groups inserted directly by compaction strategies are derived artifacts rather than raw input
        // messages, so they must not inflate RawMessageCount or displace _lastProcessedMessage.
        CompactionMessageGroup group = CreateGroup(kind, messages, this.Tokenizer, turnIndex, isDerived: true);
        this.Groups.Insert(index, group);
        return group;
    }

    /// <summary>
    /// Excludes the group at the specified index and inserts a derived replacement group immediately after it,
    /// preserving the original group's turn index and raw message tracking.
    /// </summary>
    /// <param name="index">The zero-based index of the group to replace.</param>
    /// <param name="kind">The kind of the replacement message group.</param>
    /// <param name="messages">The messages in the replacement group.</param>
    /// <param name="excludeReason">An optional reason recorded on the excluded original group.</param>
    /// <returns>The newly created derived replacement <see cref="CompactionMessageGroup"/>.</returns>
    /// <exception cref="ArgumentOutOfRangeException"><paramref name="index"/> is outside the bounds of <see cref="Groups"/>.</exception>
    /// <exception cref="ArgumentNullException"><paramref name="messages"/> is <see langword="null"/>.</exception>
    public CompactionMessageGroup ReplaceGroup(int index, CompactionGroupKind kind, IReadOnlyList<ChatMessage> messages, string? excludeReason = null)
    {
        if ((uint)index >= (uint)this.Groups.Count)
        {
            throw new ArgumentOutOfRangeException(nameof(index));
        }

        Throw.IfNull(messages);

        CompactionMessageGroup original = this.Groups[index];
        original.IsExcluded = true;
        original.ExcludeReason = excludeReason;

        CompactionMessageGroup replacement = CreateGroup(kind, messages, this.Tokenizer, original.TurnIndex, isDerived: true);
        this.Groups.Insert(index + 1, replacement);
        return replacement;
    }

    /// <summary>
    /// Replaces an existing derived group in place with updated messages and recomputed byte/token counts.
    /// </summary>
    internal CompactionMessageGroup UpdateDerivedGroup(int index, CompactionGroupKind kind, IReadOnlyList<ChatMessage> messages)
    {
        CompactionMessageGroup existing = this.Groups[index];
        CompactionMessageGroup updated = CreateGroup(kind, messages, this.Tokenizer, existing.TurnIndex, isDerived: true);
        this.Groups[index] = updated;
        return updated;
    }

    /// <summary>
    /// Records that a reduction stage evaluated <paramref name="content"/> as a no-op during this compaction
    /// pass without mutating raw history, so a downstream replacement can carry the stage marker forward.
    /// </summary>
    internal void RecordEvaluatedReductionStage(FunctionResultContent content, string stageMarker)
    {
        this._evaluatedReductionStages ??= [];
        if (!this._evaluatedReductionStages.TryGetValue(content, out List<string>? stages))
        {
            stages = [];
            this._evaluatedReductionStages[content] = stages;
        }

        if (!stages.Contains(stageMarker))
        {
            stages.Add(stageMarker);
        }
    }

    /// <summary>
    /// Returns any transient no-op reduction stage markers recorded for <paramref name="content"/> during this pass.
    /// </summary>
    internal IReadOnlyList<string>? GetEvaluatedReductionStages(FunctionResultContent content) =>
        this._evaluatedReductionStages is not null && this._evaluatedReductionStages.TryGetValue(content, out List<string>? stages)
            ? stages
            : null;

    /// <summary>
    /// Creates a new <see cref="CompactionMessageGroup"/> with byte and token counts computed using this collection's
    /// <see cref="Tokenizer"/>, and appends it to the end of the <see cref="Groups"/> list.
    /// </summary>
    /// <param name="kind">The kind of message group.</param>
    /// <param name="messages">The messages in the group.</param>
    /// <param name="turnIndex">The optional turn index to assign to the new group.</param>
    /// <returns>The newly created <see cref="CompactionMessageGroup"/>.</returns>
    public CompactionMessageGroup AddGroup(CompactionGroupKind kind, IReadOnlyList<ChatMessage> messages, int? turnIndex = null)
    {
        Throw.IfNull(messages);

        CompactionMessageGroup group = CreateGroup(kind, messages, this.Tokenizer, turnIndex, isDerived: true);
        this.Groups.Add(group);
        return group;
    }

    /// <summary>
    /// Returns only the messages from groups that are not excluded.
    /// </summary>
    /// <returns>A list of <see cref="ChatMessage"/> instances from included groups, in order.</returns>
    public IEnumerable<ChatMessage> GetIncludedMessages() =>
        this.Groups.Where(group => !group.IsExcluded).SelectMany(group => group.Messages);

    /// <summary>
    /// Returns all messages from all groups, including excluded ones.
    /// </summary>
    /// <returns>A list of all <see cref="ChatMessage"/> instances, in order.</returns>
    public IEnumerable<ChatMessage> GetAllMessages() => this.Groups.SelectMany(group => group.Messages);

    /// <summary>
    /// Gets the total number of groups, including excluded ones.
    /// </summary>
    public int TotalGroupCount => this.Groups.Count;

    /// <summary>
    /// Gets the total number of messages across all groups, including excluded ones.
    /// </summary>
    public int TotalMessageCount => this.Groups.Sum(group => group.MessageCount);

    /// <summary>
    /// Gets the total UTF-8 byte count across all groups, including excluded ones.
    /// </summary>
    public int TotalByteCount => this.Groups.Sum(group => group.ByteCount);

    /// <summary>
    /// Gets the total token count across all groups, including excluded ones.
    /// </summary>
    public int TotalTokenCount => this.Groups.Sum(group => group.TokenCount);

    /// <summary>
    /// Gets the total number of groups that are not excluded.
    /// </summary>
    public int IncludedGroupCount => this.Groups.Count(group => !group.IsExcluded);

    /// <summary>
    /// Gets the total number of messages across all included (non-excluded) groups.
    /// </summary>
    public int IncludedMessageCount => this.Groups.Where(group => !group.IsExcluded).Sum(group => group.MessageCount);

    /// <summary>
    /// Gets the total UTF-8 byte count across all included (non-excluded) groups.
    /// </summary>
    public int IncludedByteCount => this.Groups.Where(group => !group.IsExcluded).Sum(group => group.ByteCount);

    /// <summary>
    /// Gets the total token count across all included (non-excluded) groups.
    /// </summary>
    public int IncludedTokenCount => this.Groups.Where(group => !group.IsExcluded).Sum(group => group.TokenCount);

    /// <summary>
    /// Gets the total number of user turns across all groups (including those with excluded groups).
    /// </summary>
    public int TotalTurnCount => this.Groups.Select(group => group.TurnIndex).Distinct().Count(turnIndex => turnIndex is not null && turnIndex > 0);

    /// <summary>
    /// Gets the number of user turns that have at least one non-excluded group.
    /// </summary>
    public int IncludedTurnCount => this.Groups.Where(group => !group.IsExcluded && group.TurnIndex is not null && group.TurnIndex > 0).Select(group => group.TurnIndex).Distinct().Count();

    /// <summary>
    /// Gets the total number of groups across all included (non-excluded) groups that are not <see cref="CompactionGroupKind.System"/>.
    /// </summary>
    public int IncludedNonSystemGroupCount => this.Groups.Count(group => !group.IsExcluded && group.Kind != CompactionGroupKind.System);

    /// <summary>
    /// Gets the total number of original messages (excluding summaries and compaction-derived replacement groups).
    /// </summary>
    public int RawMessageCount => this.Groups.Where(IsRawGroup).Sum(group => group.MessageCount);

    /// <summary>
    /// Returns all groups that belong to the specified user turn.
    /// </summary>
    /// <param name="turnIndex">The desired turn index.</param>
    /// <returns>The groups belonging to the turn, in order.</returns>
    public IEnumerable<CompactionMessageGroup> GetTurnGroups(int turnIndex) => this.Groups.Where(group => group.TurnIndex == turnIndex);

    /// <summary>
    /// Computes the UTF-8 byte count for a set of messages across all content types.
    /// </summary>
    /// <param name="messages">The messages to compute byte count for.</param>
    /// <returns>The total UTF-8 byte count of all message content.</returns>
    internal static int ComputeByteCount(IReadOnlyList<ChatMessage> messages)
    {
        int total = 0;
        for (int i = 0; i < messages.Count; i++)
        {
            IList<AIContent> contents = messages[i].Contents;
            for (int j = 0; j < contents.Count; j++)
            {
                total += ComputeContentByteCount(contents[j]);
            }
        }

        return total;
    }

    /// <summary>
    /// Computes the token count for a set of messages using the specified tokenizer.
    /// </summary>
    /// <param name="messages">The messages to compute token count for.</param>
    /// <param name="tokenizer">The tokenizer to use for counting tokens.</param>
    /// <returns>The total token count across all message content.</returns>
    /// <remarks>
    /// Text-bearing content (<see cref="TextContent"/> and <see cref="TextReasoningContent"/>)
    /// is tokenized directly. All other content types estimate tokens as <c>byteCount / 4</c>.
    /// </remarks>
    internal static int ComputeTokenCount(IReadOnlyList<ChatMessage> messages, Tokenizer tokenizer)
    {
        int total = 0;
        for (int i = 0; i < messages.Count; i++)
        {
            IList<AIContent> contents = messages[i].Contents;
            for (int j = 0; j < contents.Count; j++)
            {
                AIContent content = contents[j];
                switch (content)
                {
                    case TextContent text:
                        if (text.Text is { Length: > 0 } t)
                        {
                            total += tokenizer.CountTokens(t);
                        }

                        break;

                    case TextReasoningContent reasoning:
                        if (reasoning.Text is { Length: > 0 } rt)
                        {
                            total += tokenizer.CountTokens(rt);
                        }

                        if (reasoning.ProtectedData is { Length: > 0 } pd)
                        {
                            total += tokenizer.CountTokens(pd);
                        }

                        break;

                    default:
                        total += ComputeContentByteCount(content) / 4;
                        break;
                }
            }
        }

        return total;
    }

    private static int ComputeContentByteCount(AIContent content, int depth = 0)
    {
        switch (content)
        {
            case TextContent text:
                return GetStringByteCount(text.Text);

            case TextReasoningContent reasoning:
                return GetStringByteCount(reasoning.Text) + GetStringByteCount(reasoning.ProtectedData);

            case DataContent data:
                return data.Data.Length + GetStringByteCount(data.MediaType) + GetStringByteCount(data.Name);

            case UriContent uri:
                return (uri.Uri is Uri uriValue ? GetStringByteCount(uriValue.OriginalString) : 0) + GetStringByteCount(uri.MediaType);

            case FunctionCallContent call:
                int callBytes = GetStringByteCount(call.CallId) + GetStringByteCount(call.Name);
                if (call.Arguments is not null)
                {
                    foreach (KeyValuePair<string, object?> arg in call.Arguments)
                    {
                        callBytes += GetStringByteCount(arg.Key);
                        callBytes += EstimateObjectByteCount(arg.Value, depth + 1);
                    }
                }

                return callBytes;

            case FunctionResultContent result:
                return GetStringByteCount(result.CallId) + EstimateObjectByteCount(result.Result, depth + 1);

            case ErrorContent error:
                return GetStringByteCount(error.Message) + GetStringByteCount(error.ErrorCode) + GetStringByteCount(error.Details);

            case HostedFileContent file:
                return GetStringByteCount(file.FileId) + GetStringByteCount(file.MediaType) + GetStringByteCount(file.Name);

            default:
                return 0;
        }
    }

    private const int MaxObjectEstimationDepth = 8;

    private bool TryFindTrailingOpenToolCallGroups(out int rawGroupIndex, out int activeDerivedGroupIndex)
    {
        for (int i = this.Groups.Count - 1; i >= 0; i--)
        {
            CompactionMessageGroup group = this.Groups[i];
            if (IsRawGroup(group))
            {
                if (group.Kind == CompactionGroupKind.ToolCall)
                {
                    if (!group.IsExcluded)
                    {
                        rawGroupIndex = i;
                        activeDerivedGroupIndex = -1;
                        return true;
                    }

                    // If the raw ToolCall group was replaced by a structure-preserving derived ToolCall
                    // group (for example after reducing an earlier parallel result), locate the active
                    // derived replacement so late results merge into both raw tracking and active output.
                    for (int j = this.Groups.Count - 1; j > i; j--)
                    {
                        CompactionMessageGroup candidate = this.Groups[j];
                        if (!candidate.IsExcluded && candidate.IsDerived && candidate.Kind == CompactionGroupKind.ToolCall)
                        {
                            rawGroupIndex = i;
                            activeDerivedGroupIndex = j;
                            return true;
                        }
                    }
                }

                break;
            }
        }

        rawGroupIndex = -1;
        activeDerivedGroupIndex = -1;
        return false;
    }

    private static int EstimateObjectByteCount(object? value, int depth = 0)
    {
        if (value is null)
        {
            return 0;
        }

        switch (value)
        {
            case string text:
                return GetStringByteCount(text);

            case JsonElement jsonElement:
                return GetStringByteCount(jsonElement.GetRawText());

            case byte[] bytes:
                return bytes.Length;
        }

        // Enforce the recursion bound before traversing AIContent, dictionaries, or enumerables
        // so cyclic graphs (such as a FunctionResultContent inside its own List<object> payload)
        // cannot cause a StackOverflowException.
        if (depth >= MaxObjectEstimationDepth)
        {
            return GetStringByteCount(value.ToString());
        }

        if (value is AIContent aiContent)
        {
            return ComputeContentByteCount(aiContent, depth + 1);
        }

        if (value is IDictionary dictionary)
        {
            int total = 0;
            foreach (DictionaryEntry entry in dictionary)
            {
                total += EstimateObjectByteCount(entry.Key, depth + 1);
                total += EstimateObjectByteCount(entry.Value, depth + 1);
            }

            return total;
        }

        if (value is IEnumerable enumerable)
        {
            int total = 0;
            foreach (object? item in enumerable)
            {
                total += EstimateObjectByteCount(item, depth + 1);
            }

            return total;
        }

        return GetStringByteCount(value.ToString());
    }

    private static int GetStringByteCount(string? value) =>
        value is { Length: > 0 } ? Encoding.UTF8.GetByteCount(value) : 0;

    /// <summary>
    /// Returns <see langword="true"/> when <paramref name="group"/> represents original input messages
    /// rather than a compaction-derived replacement or summary group.
    /// </summary>
    /// <remarks>
    /// Both <see cref="CompactionMessageGroup.IsDerived"/> and <see cref="CompactionGroupKind.Summary"/>
    /// are checked so serialized summary groups created before <see cref="CompactionMessageGroup.IsDerived"/>
    /// existed are still recognized as non-raw.
    /// </remarks>
    internal static bool IsRawGroup(CompactionMessageGroup group) =>
        !group.IsDerived && group.Kind != CompactionGroupKind.Summary;

    private static CompactionMessageGroup CreateGroup(
        CompactionGroupKind kind,
        IReadOnlyList<ChatMessage> messages,
        Tokenizer? tokenizer,
        int? turnIndex,
        bool isDerived = false)
    {
        int byteCount = ComputeByteCount(messages);
        int tokenCount = tokenizer is not null
            ? ComputeTokenCount(messages, tokenizer)
            : byteCount / 4;

        return new CompactionMessageGroup(kind, messages, byteCount, tokenCount, turnIndex, isDerived);
    }

    private static bool HasToolCalls(ChatMessage message)
    {
        foreach (AIContent content in message.Contents)
        {
            if (content is FunctionCallContent)
            {
                return true;
            }
        }

        return false;
    }

    private static bool IsToolCallContinuationStart(IList<ChatMessage> messages, int index) =>
        messages[index].Role == ChatRole.Tool ||
        (messages[index].Role == ChatRole.Assistant && HasOnlyReasoning(messages[index]) && !PrecedesToolCall(messages, index));

    private static bool PrecedesToolCall(IList<ChatMessage> messages, int index)
    {
        int lookahead = index + 1;
        while (lookahead < messages.Count &&
               messages[lookahead].Role == ChatRole.Assistant &&
               HasOnlyReasoning(messages[lookahead]))
        {
            lookahead++;
        }

        return lookahead < messages.Count &&
               messages[lookahead].Role == ChatRole.Assistant &&
               HasToolCalls(messages[lookahead]);
    }

    private static bool HasOnlyReasoning(ChatMessage message) =>
        message.Contents.Count > 0 && message.Contents.All(content => content is TextReasoningContent);

    private static bool IsSummaryMessage(ChatMessage message) =>
        message.AdditionalProperties?.TryGetValue(CompactionMessageGroup.SummaryPropertyKey, out object? value) is true
            && value switch
            {
                bool b => b,
                JsonElement j => j.ValueKind == JsonValueKind.True,
                _ => false,
            };
}
