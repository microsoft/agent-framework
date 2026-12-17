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

    /// <summary>
    /// Returns <see langword="true"/> when <paramref name="content"/> represents an already-executed
    /// informational function call (either directly or wrapped in an approval request).
    /// </summary>
    public static bool IsInformationalFunctionCall(AIContent content) =>
        TryGetInformationalFunctionCall(content, out _);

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
    /// Returns <see langword="true"/> when <paramref name="bufferedUpdates"/> can be flushed mid-stream
    /// without risking leaking a still-pending <see cref="FunctionCallContent"/> (whose
    /// <see cref="FunctionCallContent.InformationalOnly"/> flag may still be flipped in place) or an
    /// unmatched <see cref="FunctionResultContent"/> whose informational call has not yet arrived.
    /// </summary>
    public bool CanFlush(IReadOnlyList<AgentResponseUpdate> bufferedUpdates)
    {
        // Hold while any buffered call is still non-informational because FunctionInvokingChatClient
        // mutates InformationalOnly to true in place after executing the tool locally.
        for (int i = 0; i < bufferedUpdates.Count; i++)
        {
            AgentResponseUpdate update = bufferedUpdates[i];
            if (update.RawRepresentation is WorkflowEvent)
            {
                continue;
            }

            IList<AIContent> contents = update.Contents;
            for (int j = 0; j < contents.Count; j++)
            {
                if (contents[j] is FunctionCallContent { InformationalOnly: false })
                {
                    return false;
                }
            }
        }

        // Simulate pairing against a snapshot of the committed stream state so mid-stream flushing
        // resumes live streaming only after every buffered FunctionResultContent has been matched.
        Dictionary<string, CallIdState>? simulatedStates = this.CloneStates();
        Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>? waitingResults = null;
        HashSet<(int ListIndex, int ContentIndex)>? unusedSuppressed = null;

        for (int listIndex = 0; listIndex < bufferedUpdates.Count; listIndex++)
        {
            AgentResponseUpdate update = bufferedUpdates[listIndex];
            if (update.RawRepresentation is WorkflowEvent)
            {
                continue;
            }

            EvaluateContentList(
                update.Contents,
                listIndex,
                ref simulatedStates,
                ref waitingResults,
                ref unusedSuppressed,
                recordSuppressed: false);
        }

        if (waitingResults is not null)
        {
            foreach (Queue<(int ListIndex, int ContentIndex)> queue in waitingResults.Values)
            {
                if (queue.Count > 0)
                {
                    return false;
                }
            }
        }

        return true;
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
            // At response/stream completion, any remaining FunctionResultContent for a CallId that only
            // ever had informational calls (and never a client-executable call) is a duplicate server
            // result rather than a client output, so omit it to prevent leaking server data.
            foreach (KeyValuePair<string, Queue<(int ListIndex, int ContentIndex)>> entry in waitingResults)
            {
                if (entry.Value.Count > 0 &&
                    this._states.TryGetValue(entry.Key, out CallIdState? state) &&
                    state.HasInformationalCall &&
                    !state.HasClientCall)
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

    private static bool TryGetInformationalFunctionCall(AIContent content, out FunctionCallContent functionCall)
    {
        switch (content)
        {
            case FunctionCallContent { InformationalOnly: true } directCall:
                functionCall = directCall;
                return true;
            case ToolApprovalRequestContent { ToolCall: FunctionCallContent { InformationalOnly: true } approvalCall }:
                functionCall = approvalCall;
                return true;
            default:
                functionCall = null!;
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
            if (TryGetInformationalFunctionCall(content, out FunctionCallContent informationalCall))
            {
                // Match raw CallId including empty string, mirroring FunctionInvokingChatClient pairing
                // so providers that omit call IDs do not leak server-executed results or exceptions.
                if (informationalCall.CallId is { } callId)
                {
                    CallIdState state = GetOrCreateState(ref states, callId);
                    state.HasInformationalCall = true;
                    if (TryDequeueWaitingResult(waitingResults, callId, out (int ListIndex, int ContentIndex) waitingResult))
                    {
                        if (recordSuppressed)
                        {
                            (suppressedResults ??= []).Add(waitingResult);
                        }
                    }
                    else
                    {
                        state.UnmatchedCalls.Enqueue(true);
                    }
                }
            }
            else if (content is FunctionCallContent clientCall)
            {
                if (clientCall.CallId is { } callId)
                {
                    CallIdState state = GetOrCreateState(ref states, callId);
                    state.HasClientCall = true;
                    if (!TryDequeueWaitingResult(waitingResults, callId, out _))
                    {
                        state.UnmatchedCalls.Enqueue(false);
                    }
                }
            }
            else if (content is FunctionResultContent functionResult)
            {
                if (functionResult.CallId is { } callId)
                {
                    if (states is not null &&
                        states.TryGetValue(callId, out CallIdState? state) &&
                        state.UnmatchedCalls.Count > 0)
                    {
                        if (state.UnmatchedCalls.Dequeue() && recordSuppressed)
                        {
                            (suppressedResults ??= []).Add((listIndex, contentIndex));
                        }
                    }
                    else
                    {
                        waitingResults ??= new Dictionary<string, Queue<(int ListIndex, int ContentIndex)>>(StringComparer.Ordinal);
                        if (!waitingResults.TryGetValue(callId, out Queue<(int ListIndex, int ContentIndex)>? queue))
                        {
                            queue = new Queue<(int ListIndex, int ContentIndex)>();
                            waitingResults[callId] = queue;
                        }

                        queue.Enqueue((listIndex, contentIndex));
                    }
                }
            }
        }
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

    private Dictionary<string, CallIdState>? CloneStates()
    {
        if (this._states is null)
        {
            return null;
        }

        var clone = new Dictionary<string, CallIdState>(this._states.Count, StringComparer.Ordinal);
        foreach (KeyValuePair<string, CallIdState> entry in this._states)
        {
            clone[entry.Key] = entry.Value.Clone();
        }

        return clone;
    }

    private sealed class CallIdState
    {
        // FIFO queue of calls seen in document order not yet paired with a FunctionResultContent.
        // true = informational (server-executed), false = client-executable.
        public Queue<bool> UnmatchedCalls { get; } = new();

        public bool HasInformationalCall { get; set; }

        public bool HasClientCall { get; set; }

        public CallIdState Clone()
        {
            var copy = new CallIdState
            {
                HasInformationalCall = this.HasInformationalCall,
                HasClientCall = this.HasClientCall
            };
            foreach (bool isInformational in this.UnmatchedCalls)
            {
                copy.UnmatchedCalls.Enqueue(isInformational);
            }

            return copy;
        }
    }
}
