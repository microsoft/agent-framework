// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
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

    private bool _hasUnresolvedBufferedResults;
    private bool _bufferDirty;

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
    /// Records an update appended to the streaming buffer without scanning pure text or workflow updates.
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

        (this._bufferedTrackedLists ??= []).Add(contents);
        for (int i = 0; i < contents.Count; i++)
        {
            if (contents[i] is FunctionCallContent { InformationalOnly: false } mutableCall)
            {
                (this._pendingMutableCalls ??= []).Add(mutableCall);
            }
        }

        this._bufferDirty = true;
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
                this._bufferDirty = true;
            }
        }

        if (!this._bufferDirty && !promotedLiveApproval)
        {
            return !this._hasUnresolvedBufferedResults;
        }

        this._bufferDirty = false;

        if (this._bufferedTrackedLists is not { Count: > 0 })
        {
            this._hasUnresolvedBufferedResults = false;
            return true;
        }

        // Clone only the CallId states referenced by the current tracked buffer rather than all
        // historical CallIds across the stream so multi-turn streaming scales linearly.
        Dictionary<string, CallIdState>? simulatedStates = this.CloneRelevantStates(this._bufferedTrackedLists);
        Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? waitingResults = null;
        HashSet<(int ListIndex, int ContentIndex)>? unusedSuppressed = null;

        for (int listIndex = 0; listIndex < this._bufferedTrackedLists.Count; listIndex++)
        {
            EvaluateContentList(
                this._bufferedTrackedLists[listIndex],
                listIndex,
                ref simulatedStates,
                ref waitingResults,
                ref unusedSuppressed,
                recordSuppressed: false);
        }

        this._hasUnresolvedBufferedResults = HasAnyWaitingResults(waitingResults);
        return !this._hasUnresolvedBufferedResults;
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
        this._hasUnresolvedBufferedResults = false;
        this._bufferDirty = false;

        Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? waitingResults = null;
        HashSet<(int ListIndex, int ContentIndex)>? suppressedResults = null;

        for (int listIndex = 0; listIndex < contentLists.Count; listIndex++)
        {
            if (contentLists[listIndex] is { } contents)
            {
                EvaluateContentList(
                    contents,
                    listIndex,
                    ref this._states,
                    ref waitingResults,
                    ref suppressedResults,
                    recordSuppressed: true);
            }
        }

        if (isEndOfStream && waitingResults is not null && this._states is not null)
        {
            // At response/stream completion, any remaining FunctionResultContent for a CallId whose
            // most recent matched call was informational (or that only ever had informational calls)
            // is a duplicate server result rather than a client output, so omit it.
            foreach (KeyValuePair<string, Queue<(int ListIndex, int ContentIndex)>> entry in waitingResults)
            {
                if (entry.Value.Count > 0 &&
                    this._states.TryGetValue(entry.Key, out CallIdState? state) &&
                    (state.LastMatchedWasInformational || (state.HasInformationalCall && !state.HasClientCall)))
                {
                    suppressedResults ??= [];
                    while (entry.Value.Count > 0)
                    {
                        suppressedResults.Add(entry.Value.Dequeue());
                    }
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
        ref Dictionary<string, CallIdState>? states,
        ref Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? waitingResults,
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
                    CallIdState state = GetOrCreateState(ref states, callId);
                    state.HasInformationalCall = true;

                    // Deduplicate an approval wrapper + direct call alias for the same server execution
                    // (in either order, whether the same object instance or deserialized copies) so one
                    // server execution never occupies two slots and swallows a later reused client result.
                    if (!isApprovalWrapper && state.UnmatchedApprovalOnlyInformationalCalls > 0)
                    {
                        state.UnmatchedApprovalOnlyInformationalCalls--;
                        continue;
                    }

                    if (isApprovalWrapper && state.UnmatchedDirectOnlyInformationalCalls > 0)
                    {
                        state.UnmatchedDirectOnlyInformationalCalls--;
                        continue;
                    }

                    if (!isApprovalWrapper && state.LastMatchedApprovalPendingDirectAlias)
                    {
                        state.LastMatchedApprovalPendingDirectAlias = false;
                        continue;
                    }

                    if (isApprovalWrapper && state.LastMatchedDirectPendingApprovalAlias)
                    {
                        state.LastMatchedDirectPendingApprovalAlias = false;
                        continue;
                    }

                    if (TryDequeueWaitingResult(waitingResults, callId, out (int ListIndex, int ContentIndex) waitingResult))
                    {
                        state.LastMatchedWasInformational = true;
                        state.LastMatchedApprovalPendingDirectAlias = isApprovalWrapper;
                        state.LastMatchedDirectPendingApprovalAlias = !isApprovalWrapper;
                        if (recordSuppressed)
                        {
                            (suppressedResults ??= []).Add(waitingResult);
                        }
                    }
                    else
                    {
                        state.UnmatchedInformationalCalls++;
                        state.LastMatchedWasInformational = false;
                        state.LastMatchedApprovalPendingDirectAlias = false;
                        state.LastMatchedDirectPendingApprovalAlias = false;
                        if (isApprovalWrapper)
                        {
                            state.UnmatchedApprovalOnlyInformationalCalls++;
                        }
                        else
                        {
                            state.UnmatchedDirectOnlyInformationalCalls++;
                        }
                    }
                }
            }
            else if (content is FunctionCallContent clientCall)
            {
                // Do not let an unexecuted client call steal waiting results; a later informational
                // call sharing the CallId (for example "") must still be able to claim and suppress them.
                if (clientCall.CallId is { } callId)
                {
                    CallIdState state = GetOrCreateState(ref states, callId);
                    state.HasClientCall = true;
                    state.UnmatchedClientCalls++;
                    state.LastMatchedWasInformational = false;
                    state.LastMatchedApprovalPendingDirectAlias = false;
                    state.LastMatchedDirectPendingApprovalAlias = false;
                }
            }
            else if (content is FunctionResultContent functionResult)
            {
                if (functionResult.CallId is { } callId)
                {
                    if (states is not null && states.TryGetValue(callId, out CallIdState? state))
                    {
                        if (state.UnmatchedInformationalCalls > 0)
                        {
                            state.UnmatchedInformationalCalls--;
                            state.LastMatchedWasInformational = true;
                            if (state.UnmatchedApprovalOnlyInformationalCalls > 0)
                            {
                                state.UnmatchedApprovalOnlyInformationalCalls--;
                                state.LastMatchedApprovalPendingDirectAlias = true;
                                state.LastMatchedDirectPendingApprovalAlias = false;
                            }
                            else if (state.UnmatchedDirectOnlyInformationalCalls > 0)
                            {
                                state.UnmatchedDirectOnlyInformationalCalls--;
                                state.LastMatchedDirectPendingApprovalAlias = true;
                                state.LastMatchedApprovalPendingDirectAlias = false;
                            }

                            if (recordSuppressed)
                            {
                                (suppressedResults ??= []).Add((listIndex, contentIndex));
                            }
                        }
                        else if (state.UnmatchedClientCalls > 0)
                        {
                            state.UnmatchedClientCalls--;
                            state.LastMatchedWasInformational = false;
                            state.LastMatchedApprovalPendingDirectAlias = false;
                            state.LastMatchedDirectPendingApprovalAlias = false;
                        }
                        else if (state.LastMatchedWasInformational)
                        {
                            // Consecutive duplicate result for the immediately preceding server-executed call.
                            if (recordSuppressed)
                            {
                                (suppressedResults ??= []).Add((listIndex, contentIndex));
                            }
                        }
                        else
                        {
                            EnqueueWaitingResult(ref waitingResults, callId, (listIndex, contentIndex));
                        }
                    }
                    else
                    {
                        EnqueueWaitingResult(ref waitingResults, callId, (listIndex, contentIndex));
                    }
                }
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
        for (int i = this._trackedLiveApprovalCalls.Count - 1; i >= 0; i--)
        {
            FunctionCallContent call = this._trackedLiveApprovalCalls[i];
            if (call.InformationalOnly)
            {
                this._trackedLiveApprovalCalls.RemoveAt(i);
                if (call.CallId is { } callId)
                {
                    CallIdState state = GetOrCreateState(ref this._states, callId);
                    state.HasInformationalCall = true;
                    state.UnmatchedInformationalCalls++;
                    state.UnmatchedApprovalOnlyInformationalCalls++;
                    state.LastMatchedWasInformational = false;
                }

                anyPromoted = true;
            }
        }

        return anyPromoted;
    }

    private static bool HasAnyWaitingResults(Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? waitingResults)
    {
        if (waitingResults is null)
        {
            return false;
        }

        foreach (Queue<(int ListIndex, int ContentIndex)> queue in waitingResults.Values)
        {
            if (queue.Count > 0)
            {
                return true;
            }
        }

        return false;
    }

    private static void EnqueueWaitingResult(
        ref Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? waitingResults,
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
    }

    private static CallIdState GetOrCreateState(ref Dictionary<string, CallIdState>? states, string callId)
    {
        states ??= new Dictionary<string, CallIdState>(StringComparer.Ordinal);
        if (!states.TryGetValue(callId, out CallIdState? state))
        {
            state = new CallIdState();
            states[callId] = state;
        }

        return state;
    }

    private static bool TryDequeueWaitingResult(
        Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? waitingResults,
        string callId,
        out (int ListIndex, int ContentIndex) resultPosition)
    {
        if (waitingResults is not null &&
            waitingResults.TryGetValue(callId, out Queue<(int ListIndex, int ContentIndex)>? queue) &&
            queue.Count > 0)
        {
            resultPosition = queue.Dequeue();
            return true;
        }

        resultPosition = default;
        return false;
    }

    private Dictionary<string, CallIdState>? CloneRelevantStates(List<IList<AIContent>> trackedLists)
    {
        if (this._states is null)
        {
            return null;
        }

        Dictionary<string, CallIdState>? clone = null;
        for (int i = 0; i < trackedLists.Count; i++)
        {
            IList<AIContent> contents = trackedLists[i];
            for (int j = 0; j < contents.Count; j++)
            {
                string? callId = contents[j] switch
                {
                    FunctionCallContent fcc => fcc.CallId,
                    FunctionResultContent frc => frc.CallId,
                    ToolApprovalRequestContent { ToolCall: FunctionCallContent { InformationalOnly: true } approvalCall } => approvalCall.CallId,
                    _ => null
                };

                if (callId is not null &&
                    clone?.ContainsKey(callId) != true &&
                    this._states.TryGetValue(callId, out CallIdState? existing))
                {
                    (clone ??= new Dictionary<string, CallIdState>(StringComparer.Ordinal))[callId] = existing.Clone();
                }
            }
        }

        return clone;
    }

    private sealed class CallIdState
    {
        public int UnmatchedInformationalCalls { get; set; }

        public int UnmatchedClientCalls { get; set; }

        public int UnmatchedApprovalOnlyInformationalCalls { get; set; }

        public int UnmatchedDirectOnlyInformationalCalls { get; set; }

        public bool LastMatchedWasInformational { get; set; }

        public bool LastMatchedApprovalPendingDirectAlias { get; set; }

        public bool LastMatchedDirectPendingApprovalAlias { get; set; }

        public bool HasInformationalCall { get; set; }

        public bool HasClientCall { get; set; }

        public CallIdState Clone() => new()
        {
            UnmatchedInformationalCalls = this.UnmatchedInformationalCalls,
            UnmatchedClientCalls = this.UnmatchedClientCalls,
            UnmatchedApprovalOnlyInformationalCalls = this.UnmatchedApprovalOnlyInformationalCalls,
            UnmatchedDirectOnlyInformationalCalls = this.UnmatchedDirectOnlyInformationalCalls,
            LastMatchedWasInformational = this.LastMatchedWasInformational,
            LastMatchedApprovalPendingDirectAlias = this.LastMatchedApprovalPendingDirectAlias,
            LastMatchedDirectPendingApprovalAlias = this.LastMatchedDirectPendingApprovalAlias,
            HasInformationalCall = this.HasInformationalCall,
            HasClientCall = this.HasClientCall
        };
    }
}
