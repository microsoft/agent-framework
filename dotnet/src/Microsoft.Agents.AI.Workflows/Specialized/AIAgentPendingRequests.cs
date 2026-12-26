// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Workflows.Specialized;

internal sealed class AIAgentPendingRequests
{
    internal sealed record RequestState(AIContent Request, AIContent? Response = null);

    private readonly ConcurrentOrderedDictionary<(Type RequestType, string Id), RequestState> _requests = new();

    public AIAgentPendingRequests()
    {
    }

    public AIAgentPendingRequests(IEnumerable<RequestState> requests)
    {
        foreach (RequestState request in requests)
        {
            if (!this._requests.TryAdd(GetKey(request.Request), request))
            {
                throw new ArgumentException("Duplicate pending requests are not supported.", nameof(requests));
            }
        }
    }

    public bool HasPendingRequests => this._requests.Any(state => state.Response is null);

    public bool TryAdd(AIContent request) => this._requests.TryAdd(GetKey(request), new(request));

    public bool TryRemove(AIContent response) => this._requests.TryRemove(GetKey(response), out _);

    public bool TryRecordResponse(AIContent response)
    {
        var key = GetKey(response);
        while (this._requests.TryGetValue(key, out RequestState? state) && state.Response is null)
        {
            if (this._requests.TryUpdate(key, state with { Response = response }, state))
            {
                return true;
            }
        }

        return false;
    }

    public RequestState[] TakeResponses()
        => this._requests.TryDrain(state => state.Response is not null, out var entries)
            ? entries.Select(item => item.Value).ToArray()
            : [];

    public RequestState[] ToArray() => this._requests.ToArray().Select(item => item.Value).ToArray();

    public void Clear() => this._requests.Clear();

    private static (Type RequestType, string Id) GetKey(AIContent content) => content switch
    {
        ToolApprovalRequestContent request => (typeof(ToolApprovalRequestContent), request.RequestId),
        ToolApprovalResponseContent response => (typeof(ToolApprovalRequestContent), response.RequestId),
        FunctionCallContent request => (typeof(FunctionCallContent), request.CallId),
        FunctionResultContent response => (typeof(FunctionCallContent), response.CallId),
        _ => throw new ArgumentException("Expected a tool approval or function call request or response.", nameof(content)),
    };
}
