// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using Microsoft.Agents.AI.Workflows;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hosting.OpenAI.Responses;

/// <summary>
/// Tracks server-executed (<see cref="FunctionCallContent.InformationalOnly"/>) function calls and
/// pairs them with their corresponding <see cref="FunctionResultContent"/> items in document order.
/// </summary>
internal sealed class InformationalFunctionCallTracker
{
    private Dictionary<string, CallIdState>? _states;

    // Buffered FunctionCallContent instances that started non-informational and may be flipped
    // in place by FunctionInvokingChatClient on a subsequent MoveNextAsync().
    private List<FunctionCallContent>? _pendingMutableCalls;

    // Live ToolApprovalRequestContent calls emitted unbuffered so live approvals stay responsive,
    // tracked here so a deferred InformationalOnly flip still suppresses their paired FunctionResultContent.
    private List<FunctionCallContent>? _trackedLiveApprovalCalls;

    // Compact subset of buffered update content lists that contain tracked function content.
    // Pure text/reasoning/usage/workflow updates are excluded so CanFlush stays O(1) per non-tracked chunk.
    private List<IList<AIContent>>? _bufferedTrackedLists;

    // Incremental tentative simulation state for CanFlush() so N unmatched FunctionResultContent
    // updates execute in O(N) total time instead of replaying prefixes 1..N.
    private Dictionary<string, CallIdState>? _simStates;
    private Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? _simWaitingResults;
    private int _simWaitingCount;
    private bool _simNeedsRebuild;

    /// <summary>
    /// Returns <see langword="true"/> when <paramref name="content"/> represents an already-executed
    /// informational function call (either directly or wrapped in an approval request).
    /// </summary>
    public static bool IsInformationalFunctionCall(AIContent content) =>
        TryGetInformationalFunctionCall(content, out _, out _);

    /// <summary>
    /// Returns <see langword="true"/> when <paramref name="contents"/> contains any function call,
    /// function result, or informational approval request that participates in suppression tracking.
    /// </summary>
    public static bool ContainsTrackedFunctionContent(IList<AIContent> contents)
    {
        for (int i = 0; i < contents.Count; i++)
        {
            if (contents[i] is FunctionCallContent or FunctionResultContent or ToolApprovalRequestContent { ToolCall: FunctionCallContent { InformationalOnly: true } })
            {
                return true;
            }
        }

        return false;
    }

    /// <summary>
    /// Registers a live (currently non-informational) approval request's wrapped function call so that
    /// if the upstream client later mutates <see cref="FunctionCallContent.InformationalOnly"/> to
    /// <see langword="true"/> in place, its paired <see cref="FunctionResultContent"/> is still suppressed.
    /// </summary>
    public void TrackLiveApprovalCall(FunctionCallContent functionCall)
    {
        (this._trackedLiveApprovalCalls ??= []).Add(functionCall);
    }

    /// <summary>
    /// Records an update appended to the streaming buffer and incrementally advances tentative
    /// simulation state in O(1) for non-tracked updates and unmatched results.
    /// </summary>
    public void OnUpdateBuffered(AgentResponseUpdate update)
    {
        if (update.RawRepresentation is WorkflowEvent)
        {
            return;
        }

        IList<AIContent> contents = update.Contents;
        if (!ContainsTrackedFunctionContent(contents))
        {
            return;
        }

        int trackedIndex = this._bufferedTrackedLists?.Count ?? 0;
        (this._bufferedTrackedLists ??= []).Add(contents);

        for (int i = 0; i < contents.Count; i++)
        {
            if (contents[i] is FunctionCallContent { InformationalOnly: false } mutableCall)
            {
                (this._pendingMutableCalls ??= []).Add(mutableCall);
            }
        }

        if (this._pendingMutableCalls is { Count: > 0 })
        {
            // CanFlush returns false immediately while mutable calls remain pending, and will rebuild
            // once if those calls flip InformationalOnly to true in place.
            this._simNeedsRebuild = true;
            return;
        }

        if (!this._simNeedsRebuild)
        {
            HashSet<(int ListIndex, int ContentIndex)>? unusedSuppressed = null;
            Dictionary<string, List<(int ListIndex, int ContentIndex)>>? unusedTentative = null;
            EvaluateContentList(
                contents,
                trackedIndex,
                committedStates: this._states,
                ref this._simStates,
                ref this._simWaitingResults,
                ref this._simWaitingCount,
                ref unusedTentative,
                ref unusedSuppressed,
                recordSuppressed: false);
        }
    }

    /// <summary>
    /// Returns <see langword="true"/> when all buffered updates can be flushed mid-stream without
    /// risking leaking a still-pending <see cref="FunctionCallContent"/> (whose
    /// <see cref="FunctionCallContent.InformationalOnly"/> flag may still be flipped in place) or an
    /// unmatched <see cref="FunctionResultContent"/> whose informational call has not yet arrived.
    /// </summary>
    public bool CanFlush()
    {
        bool promotedLiveApproval = this.PromoteFlippedLiveApprovalCalls();

        // Hold while any buffered call is still non-informational because FunctionInvokingChatClient
        // mutates InformationalOnly to true in place after executing the tool locally.
        if (this._pendingMutableCalls is { Count: > 0 })
        {
            bool anyFlipped = false;
            for (int i = this._pendingMutableCalls.Count - 1; i >= 0; i--)
            {
                if (this._pendingMutableCalls[i].InformationalOnly)
                {
                    this._pendingMutableCalls.RemoveAt(i);
                    anyFlipped = true;
                }
            }

            if (this._pendingMutableCalls.Count > 0)
            {
                return false;
            }

            if (anyFlipped)
            {
                this._simNeedsRebuild = true;
            }
        }

        if (promotedLiveApproval)
        {
            this._simNeedsRebuild = true;
        }

        if (this._simNeedsRebuild)
        {
            this._simNeedsRebuild = false;
            this._simStates = null;
            this._simWaitingResults = null;
            this._simWaitingCount = 0;

            if (this._bufferedTrackedLists is { Count: > 0 })
            {
                HashSet<(int ListIndex, int ContentIndex)>? unusedSuppressed = null;
                Dictionary<string, List<(int ListIndex, int ContentIndex)>>? unusedTentative = null;
                for (int i = 0; i < this._bufferedTrackedLists.Count; i++)
                {
                    EvaluateContentList(
                        this._bufferedTrackedLists[i],
                        i,
                        committedStates: this._states,
                        ref this._simStates,
                        ref this._simWaitingResults,
                        ref this._simWaitingCount,
                        ref unusedTentative,
                        ref unusedSuppressed,
                        recordSuppressed: false);
                }
            }
        }

        return this._simWaitingCount == 0;
    }

    /// <summary>
    /// Evaluates an ordered sequence of content lists, advancing this tracker's state and returning
    /// the <c>(ListIndex, ContentIndex)</c> positions of <see cref="FunctionResultContent"/> items
    /// that must be omitted.
    /// </summary>
    public HashSet<(int ListIndex, int ContentIndex)>? EvaluateBatch(
        IReadOnlyList<IList<AIContent>?> contentLists,
        bool isEndOfStream)
    {
        this.PromoteFlippedLiveApprovalCalls();
        this._pendingMutableCalls?.Clear();
        this._bufferedTrackedLists?.Clear();
        this._simStates = null;
        this._simWaitingResults = null;
        this._simWaitingCount = 0;
        this._simNeedsRebuild = false;

        Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? waitingResults = null;
        Dictionary<string, List<(int ListIndex, int ContentIndex)>>? tentativeClientResults = null;
        HashSet<(int ListIndex, int ContentIndex)>? suppressedResults = null;
        int waitingCount = 0;

        for (int listIndex = 0; listIndex < contentLists.Count; listIndex++)
        {
            if (contentLists[listIndex] is { } contents)
            {
                EvaluateContentList(
                    contents,
                    listIndex,
                    committedStates: null,
                    ref this._states,
                    ref waitingResults,
                    ref waitingCount,
                    ref tentativeClientResults,
                    ref suppressedResults,
                    recordSuppressed: true);
            }
        }

        // Reclaim tentative client matches when a later informational call sharing the same CallId
        // in this batch remained unmatched (for example: [client call, server result, informational call]).
        if (tentativeClientResults is not null && this._states is not null)
        {
            foreach (KeyValuePair<string, List<(int ListIndex, int ContentIndex)>> entry in tentativeClientResults)
            {
                List<(int ListIndex, int ContentIndex)> matches = entry.Value;
                if (matches.Count > 0 &&
                    this._states.TryGetValue(entry.Key, out CallIdState? state) &&
                    state.UnmatchedInformationalCalls > 0)
                {
                    while (state.UnmatchedInformationalCalls > 0 && matches.Count > 0)
                    {
                        int lastIndex = matches.Count - 1;
                        (int ListIndex, int ContentIndex) reclaimed = matches[lastIndex];
                        matches.RemoveAt(lastIndex);
                        state.UnmatchedInformationalCalls--;
                        state.UnmatchedClientCalls++;
                        state.LastMatchedWasInformational = true;
                        MoveEarliestUnmatchedToPendingAlias(state);
                        (suppressedResults ??= []).Add(reclaimed);
                    }
                }
            }
        }

        if (isEndOfStream && waitingResults is not null && this._states is not null)
        {
            // At response/stream completion, any remaining FunctionResultContent for a CallId whose
            // most recent matched call was informational (or that only ever had informational calls)
            // is a duplicate server result rather than a client output, so omit it.
            foreach (Queue<(int ListIndex, int ContentIndex)> queue in waitingResults
                .Where(entry =>
                    entry.Value.Count > 0 &&
                    this._states.TryGetValue(entry.Key, out CallIdState? state) &&
                    (state.LastMatchedWasInformational || (state.HasInformationalCall && !state.HasClientCall)))
                .Select(static entry => entry.Value))
            {
                suppressedResults ??= [];
                while (queue.Count > 0)
                {
                    suppressedResults.Add(queue.Dequeue());
                }
            }
        }

        return suppressedResults;
    }

    private static bool TryGetInformationalFunctionCall(
        AIContent content,
        out FunctionCallContent functionCall,
        out bool isApprovalWrapper)
    {
        switch (content)
        {
            case FunctionCallContent { InformationalOnly: true } directCall:
                functionCall = directCall;
                isApprovalWrapper = false;
                return true;
            case ToolApprovalRequestContent { ToolCall: FunctionCallContent { InformationalOnly: true } approvalCall }:
                functionCall = approvalCall;
                isApprovalWrapper = true;
                return true;
            default:
                functionCall = null!;
                isApprovalWrapper = false;
                return false;
        }
    }

    private static void EvaluateContentList(
        IList<AIContent> contents,
        int listIndex,
        Dictionary<string, CallIdState>? committedStates,
        ref Dictionary<string, CallIdState>? states,
        ref Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? waitingResults,
        ref int waitingCount,
        ref Dictionary<string, List<(int ListIndex, int ContentIndex)>>? tentativeClientResults,
        ref HashSet<(int ListIndex, int ContentIndex)>? suppressedResults,
        bool recordSuppressed)
    {
        for (int contentIndex = 0; contentIndex < contents.Count; contentIndex++)
        {
            AIContent content = contents[contentIndex];
            if (TryGetInformationalFunctionCall(content, out FunctionCallContent informationalCall, out bool isApprovalWrapper))
            {
                // Match raw CallId including empty string, mirroring FunctionInvokingChatClient pairing
                // so providers that omit call IDs do not leak server-executed results or exceptions.
                if (informationalCall.CallId is { } callId)
                {
                    RecordInformationalCall(
                        informationalCall,
                        callId,
                        isApprovalWrapper,
                        committedStates,
                        ref states,
                        waitingResults,
                        ref waitingCount,
                        ref suppressedResults,
                        recordSuppressed);
                }
            }
            else if (content is FunctionCallContent { CallId: { } callId })
            {
                // Do not let an unexecuted client call steal waiting results; a later informational
                // call sharing the CallId (for example "") must still be able to claim and suppress them.
                CallIdState state = GetOrCreateState(committedStates, ref states, callId);
                state.HasClientCall = true;
                state.UnmatchedClientCalls++;
                state.LastMatchedWasInformational = false;
                state.LastMatchedApprovalPendingDirectAliases?.Clear();
                state.LastMatchedDirectPendingApprovalAliases?.Clear();
            }
            else if (content is FunctionResultContent { CallId: { } resultCallId })
            {
                if (TryGetState(committedStates, ref states, resultCallId, out CallIdState? state))
                {
                    if (state.UnmatchedInformationalCalls > 0)
                    {
                        state.UnmatchedInformationalCalls--;
                        state.LastMatchedWasInformational = true;
                        MoveEarliestUnmatchedToPendingAlias(state);

                        if (recordSuppressed)
                        {
                            (suppressedResults ??= []).Add((listIndex, contentIndex));
                        }
                    }
                    else if (state.LastMatchedWasInformational)
                    {
                        // Check consecutive duplicate server results before falling back to an
                        // unanswered client call sharing the same CallId.
                        if (recordSuppressed)
                        {
                            (suppressedResults ??= []).Add((listIndex, contentIndex));
                        }
                    }
                    else if (state.UnmatchedClientCalls > 0)
                    {
                        state.UnmatchedClientCalls--;
                        state.LastMatchedWasInformational = false;
                        state.LastMatchedApprovalPendingDirectAliases?.Clear();
                        state.LastMatchedDirectPendingApprovalAliases?.Clear();

                        if (recordSuppressed)
                        {
                            tentativeClientResults ??= new Dictionary<string, List<(int ListIndex, int ContentIndex)>>(StringComparer.Ordinal);
                            if (!tentativeClientResults.TryGetValue(resultCallId, out List<(int ListIndex, int ContentIndex)>? matches))
                            {
                                matches = [];
                                tentativeClientResults[resultCallId] = matches;
                            }

                            matches.Add((listIndex, contentIndex));
                        }
                    }
                    else
                    {
                        EnqueueWaitingResult(ref waitingResults, ref waitingCount, resultCallId, (listIndex, contentIndex));
                    }
                }
                else
                {
                    EnqueueWaitingResult(ref waitingResults, ref waitingCount, resultCallId, (listIndex, contentIndex));
                }
            }
        }
    }

    private static void RecordInformationalCall(
        FunctionCallContent informationalCall,
        string callId,
        bool isApprovalWrapper,
        Dictionary<string, CallIdState>? committedStates,
        ref Dictionary<string, CallIdState>? states,
        Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? waitingResults,
        ref int waitingCount,
        ref HashSet<(int ListIndex, int ContentIndex)>? suppressedResults,
        bool recordSuppressed)
    {
        CallIdState state = GetOrCreateState(committedStates, ref states, callId);
        state.HasInformationalCall = true;

        // Deduplicate only when the approval wrapper and direct call represent the same execution
        // (same instance, or matching Name and equivalent Arguments across serialization boundaries)
        // so distinct functions sharing CallId == "" still count as separate executions.
        if (!isApprovalWrapper &&
            (TryRemoveMatchingCall(state.UnmatchedApprovalOnlyCalls, informationalCall) ||
             TryRemoveMatchingCall(state.LastMatchedApprovalPendingDirectAliases, informationalCall)))
        {
            return;
        }

        if (isApprovalWrapper &&
            (TryRemoveMatchingCall(state.UnmatchedDirectOnlyCalls, informationalCall) ||
             TryRemoveMatchingCall(state.LastMatchedDirectPendingApprovalAliases, informationalCall)))
        {
            return;
        }

        if (TryDequeueWaitingResult(waitingResults, ref waitingCount, callId, out (int ListIndex, int ContentIndex) waitingResult))
        {
            state.LastMatchedWasInformational = true;
            if (isApprovalWrapper)
            {
                (state.LastMatchedApprovalPendingDirectAliases ??= []).Add(informationalCall);
            }
            else
            {
                (state.LastMatchedDirectPendingApprovalAliases ??= []).Add(informationalCall);
            }

            if (recordSuppressed)
            {
                (suppressedResults ??= []).Add(waitingResult);
            }
        }
        else
        {
            state.UnmatchedInformationalCalls++;
            state.LastMatchedWasInformational = false;
            if (isApprovalWrapper)
            {
                (state.UnmatchedApprovalOnlyCalls ??= []).Add(informationalCall);
            }
            else
            {
                (state.UnmatchedDirectOnlyCalls ??= []).Add(informationalCall);
            }
        }
    }

    private bool PromoteFlippedLiveApprovalCalls()
    {
        if (this._trackedLiveApprovalCalls is not { Count: > 0 })
        {
            return false;
        }

        bool anyPromoted = false;
        int unusedWaitingCount = 0;
        HashSet<(int ListIndex, int ContentIndex)>? unusedSuppressed = null;
        for (int i = this._trackedLiveApprovalCalls.Count - 1; i >= 0; i--)
        {
            FunctionCallContent call = this._trackedLiveApprovalCalls[i];
            if (call.InformationalOnly)
            {
                this._trackedLiveApprovalCalls.RemoveAt(i);
                if (call.CallId is { } callId)
                {
                    RecordInformationalCall(
                        call,
                        callId,
                        isApprovalWrapper: true,
                        committedStates: null,
                        ref this._states,
                        waitingResults: null,
                        ref unusedWaitingCount,
                        ref unusedSuppressed,
                        recordSuppressed: false);
                }

                anyPromoted = true;
            }
        }

        return anyPromoted;
    }

    private static void MoveEarliestUnmatchedToPendingAlias(CallIdState state)
    {
        if (state.UnmatchedApprovalOnlyCalls is { Count: > 0 })
        {
            FunctionCallContent matched = state.UnmatchedApprovalOnlyCalls[0];
            state.UnmatchedApprovalOnlyCalls.RemoveAt(0);
            (state.LastMatchedApprovalPendingDirectAliases ??= []).Add(matched);
        }
        else if (state.UnmatchedDirectOnlyCalls is { Count: > 0 })
        {
            FunctionCallContent matched = state.UnmatchedDirectOnlyCalls[0];
            state.UnmatchedDirectOnlyCalls.RemoveAt(0);
            (state.LastMatchedDirectPendingApprovalAliases ??= []).Add(matched);
        }
    }

    private static bool TryRemoveMatchingCall(List<FunctionCallContent>? candidates, FunctionCallContent call)
    {
        if (candidates is not { Count: > 0 })
        {
            return false;
        }

        for (int i = 0; i < candidates.Count; i++)
        {
            if (IsSameCallExecution(candidates[i], call))
            {
                candidates.RemoveAt(i);
                return true;
            }
        }

        return false;
    }

    private static bool IsSameCallExecution(FunctionCallContent first, FunctionCallContent second) =>
        ReferenceEquals(first, second) ||
        (string.Equals(first.Name, second.Name, StringComparison.Ordinal) &&
         AreArgumentsEquivalent(first.Arguments, second.Arguments));

    private static bool AreArgumentsEquivalent(
        IDictionary<string, object?>? first,
        IDictionary<string, object?>? second)
    {
        int firstCount = first?.Count ?? 0;
        int secondCount = second?.Count ?? 0;
        if (firstCount != secondCount)
        {
            return false;
        }

        if (firstCount == 0)
        {
            return true;
        }

        foreach (KeyValuePair<string, object?> entry in first!)
        {
            if (!second!.TryGetValue(entry.Key, out object? otherValue) ||
                !AreArgumentValuesEquivalent(entry.Value, otherValue))
            {
                return false;
            }
        }

        return true;
    }

    private static bool AreArgumentValuesEquivalent(object? first, object? second)
    {
        if (Equals(first, second))
        {
            return true;
        }

        if (first is JsonElement firstElement && second is JsonElement secondElement)
        {
            return JsonElement.DeepEquals(firstElement, secondElement);
        }

        return string.Equals(
            FormatArgumentValue(first),
            FormatArgumentValue(second),
            StringComparison.Ordinal);
    }

    private static string? FormatArgumentValue(object? value) =>
        value switch
        {
            null => null,
            JsonElement { ValueKind: JsonValueKind.Null or JsonValueKind.Undefined } => null,
            JsonElement { ValueKind: JsonValueKind.String } textElement => textElement.GetString(),
            JsonElement element => element.GetRawText(),
            bool flag => flag ? "true" : "false",
            IFormattable formattable => formattable.ToString(null, System.Globalization.CultureInfo.InvariantCulture),
            _ => value.ToString()
        };

    private static void EnqueueWaitingResult(
        ref Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? waitingResults,
        ref int waitingCount,
        string callId,
        (int ListIndex, int ContentIndex) position)
    {
        waitingResults ??= new Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>(StringComparer.Ordinal);
        if (!waitingResults.TryGetValue(callId, out Queue<(int ListIndex, int ContentIndex)>? queue))
        {
            queue = new Queue<(int ListIndex, int ContentIndex)>();
            waitingResults[callId] = queue;
        }

        queue.Enqueue(position);
        waitingCount++;
    }

    private static bool TryGetState(
        Dictionary<string, CallIdState>? committedStates,
        ref Dictionary<string, CallIdState>? states,
        string callId,
        out CallIdState state)
    {
        if (states is not null && states.TryGetValue(callId, out CallIdState? existing))
        {
            state = existing;
            return true;
        }

        if (committedStates is not null && committedStates.TryGetValue(callId, out CallIdState? committed))
        {
            state = committed.Clone();
            (states ??= new Dictionary<string, CallIdState>(StringComparer.Ordinal))[callId] = state;
            return true;
        }

        state = null!;
        return false;
    }

    private static CallIdState GetOrCreateState(
        Dictionary<string, CallIdState>? committedStates,
        ref Dictionary<string, CallIdState>? states,
        string callId)
    {
        if (TryGetState(committedStates, ref states, callId, out CallIdState existing))
        {
            return existing;
        }

        CallIdState state = new();
        (states ??= new Dictionary<string, CallIdState>(StringComparer.Ordinal))[callId] = state;
        return state;
    }

    private static bool TryDequeueWaitingResult(
        Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? waitingResults,
        ref int waitingCount,
        string callId,
        out (int ListIndex, int ContentIndex) resultPosition)
    {
        if (waitingResults is not null &&
            waitingResults.TryGetValue(callId, out Queue<(int ListIndex, int ContentIndex)>? queue) &&
            queue.Count > 0)
        {
            resultPosition = queue.Dequeue();
            waitingCount--;
            return true;
        }

        resultPosition = default;
        return false;
    }

    private sealed class CallIdState
    {
        public int UnmatchedInformationalCalls { get; set; }

        public int UnmatchedClientCalls { get; set; }

        public List<FunctionCallContent>? UnmatchedApprovalOnlyCalls { get; set; }

        public List<FunctionCallContent>? UnmatchedDirectOnlyCalls { get; set; }

        public List<FunctionCallContent>? LastMatchedApprovalPendingDirectAliases { get; set; }

        public List<FunctionCallContent>? LastMatchedDirectPendingApprovalAliases { get; set; }

        public bool LastMatchedWasInformational { get; set; }

        public bool HasInformationalCall { get; set; }

        public bool HasClientCall { get; set; }

        public CallIdState Clone() => new()
        {
            UnmatchedInformationalCalls = this.UnmatchedInformationalCalls,
            UnmatchedClientCalls = this.UnmatchedClientCalls,
            UnmatchedApprovalOnlyCalls = this.UnmatchedApprovalOnlyCalls is null ? null : [.. this.UnmatchedApprovalOnlyCalls],
            UnmatchedDirectOnlyCalls = this.UnmatchedDirectOnlyCalls is null ? null : [.. this.UnmatchedDirectOnlyCalls],
            LastMatchedApprovalPendingDirectAliases = this.LastMatchedApprovalPendingDirectAliases is null ? null : [.. this.LastMatchedApprovalPendingDirectAliases],
            LastMatchedDirectPendingApprovalAliases = this.LastMatchedDirectPendingApprovalAliases is null ? null : [.. this.LastMatchedDirectPendingApprovalAliases],
            LastMatchedWasInformational = this.LastMatchedWasInformational,
            HasInformationalCall = this.HasInformationalCall,
            HasClientCall = this.HasClientCall
        };
    }
}
