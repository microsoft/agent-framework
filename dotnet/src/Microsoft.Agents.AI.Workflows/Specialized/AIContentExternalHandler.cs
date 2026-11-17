// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Workflows.Specialized;

internal sealed class AIContentExternalHandler<TRequestContent, TResponseContent>
    where TRequestContent : AIContent
    where TResponseContent : AIContent
{
    private readonly PortBinding? _portBinding;
    private readonly string _portId;
    private ConcurrentOrderedDictionary<string, RequestState> _pendingRequests = new();

    internal sealed record RequestState(TRequestContent Request, int Order, TResponseContent? Response = null);

    public AIContentExternalHandler(ref ProtocolBuilder protocolBuilder, string portId, bool intercepted, Func<TResponseContent, IWorkflowContext, CancellationToken, ValueTask> handler)
    {
        this._portId = portId;
        PortBinding? portBinding = null;
        protocolBuilder = protocolBuilder.ConfigureRoutes(routeBuilder => ConfigureRoutes(routeBuilder, out portBinding));
        this._portBinding = portBinding;

        if (intercepted)
        {
            protocolBuilder = protocolBuilder.SendsMessage<TRequestContent>();
        }

        void ConfigureRoutes(RouteBuilder routeBuilder, out PortBinding? portBinding)
        {
            if (intercepted)
            {
                portBinding = null;
                routeBuilder.AddHandler(handler);
            }
            else
            {
                routeBuilder.AddPortHandler<TRequestContent, TResponseContent>(portId, handler, out portBinding);
            }
        }
    }

    public bool HasPendingRequests => this._pendingRequests.Any(state => state.Response is null);

    public void ClearPendingRequests() => this._pendingRequests.Clear();

    public ValueTask ProcessRequestContentAsync(string id, TRequestContent requestContent, IWorkflowContext context, int order = 0, CancellationToken cancellationToken = default)
    {
        if (!this._pendingRequests.TryAdd(id, new(requestContent, order)))
        {
            // Request is already pending; treat as an idempotent re-emission.
            // Do not repost to the sink because request IDs must remain unique while pending.
            return default;
        }

        return this.IsIntercepted
             ? context.SendMessageAsync(requestContent, cancellationToken: cancellationToken)
             : this._portBinding.PostRequestAsync(requestContent, this.CreateExternalRequestId(id), cancellationToken);
    }

    public bool MarkRequestAsHandled(string id)
    {
        return this.MarkRequestAsHandled(id, out _);
    }

    public bool MarkRequestAsHandled(string id, [NotNullWhen(true)] out TRequestContent? request)
    {
        if (this._pendingRequests.TryRemove(id, out RequestState? state))
        {
            request = state.Request;
            return true;
        }

        request = null;
        return false;
    }

    public bool TryRecordResponse(string id, TResponseContent response)
    {
        while (this._pendingRequests.TryGetValue(id, out RequestState? state) && state.Response is null)
        {
            if (this._pendingRequests.TryUpdate(id, state with { Response = response }, state))
            {
                return true;
            }
        }

        return false;
    }

    public (TRequestContent Request, TResponseContent Response, int Order)[] TakeResponses()
    {
        return this._pendingRequests.TryDrain(state => state.Response is not null, out var entries)
            ? entries.Select(item => (item.Value.Request, item.Value.Response!, item.Value.Order)).ToArray()
            : [];
    }

    [MemberNotNullWhen(false, nameof(_portBinding))]
    private bool IsIntercepted => this._portBinding == null;

    private string CreateExternalRequestId(string requestId) => $"{this._portId.Length}:{this._portId}:{requestId}";

    private static string MakeKey(string id) => $"{id}_PendingRequests";

    public async ValueTask OnCheckpointingAsync(string id, IWorkflowContext context, CancellationToken cancellationToken = default)
    {
        await context.QueueStateUpdateAsync(MakeKey(id), this._pendingRequests.ToArray(), cancellationToken: cancellationToken)
                     .ConfigureAwait(false);
    }

    public async ValueTask OnCheckpointRestoredAsync(string id, IWorkflowContext context, CancellationToken cancellationToken = default)
    {
        KeyValuePair<string, RequestState>[]? loadedState =
            await context.ReadStateAsync<KeyValuePair<string, RequestState>[]>(MakeKey(id), cancellationToken: cancellationToken)
                         .ConfigureAwait(false);

        if (loadedState != null)
        {
            this._pendingRequests = new ConcurrentOrderedDictionary<string, RequestState>(loadedState);
        }
    }
}
