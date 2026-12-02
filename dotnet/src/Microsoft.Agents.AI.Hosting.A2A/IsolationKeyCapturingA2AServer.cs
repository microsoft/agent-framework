// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Runtime.CompilerServices;
using System.Threading;
using System.Threading.Tasks;
using A2A;
using Microsoft.Extensions.Logging;

namespace Microsoft.Agents.AI.Hosting.A2A;

/// <summary>
/// An <see cref="A2AServer"/> that ensures the caller's isolation key is resolved before message execution
/// can detach from the originating call.
/// </summary>
/// <remarks>
/// When requests enter through ASP.NET Core A2A endpoints (<c>MapA2AHttpJson</c> / <c>MapA2AJsonRpc</c>),
/// the isolation key is already resolved eagerly from <c>HttpContext</c> and pushed into
/// <see cref="A2AIsolationKeyScope"/>, so this server passes through without re-invoking the provider.
/// For direct non-HTTP invocations whose provider depends on request lifetime, this server resolves and
/// captures the immutable key before <see cref="A2AServer"/> spawns background execution tasks.
/// </remarks>
internal sealed class IsolationKeyCapturingA2AServer : A2AServer, IIsolationKeyProviderSource
{
    public IsolationKeyCapturingA2AServer(
        IAgentHandler handler,
        ITaskStore taskStore,
        ChannelEventNotifier notifier,
        ILogger<A2AServer> logger,
        AgentIsolationKeyProvider keyProvider,
        A2AServerOptions? options = null)
        : base(handler, taskStore, notifier, logger, options)
    {
        ArgumentNullException.ThrowIfNull(keyProvider);

        this.IsolationKeyProvider = keyProvider;
    }

    public AgentIsolationKeyProvider IsolationKeyProvider { get; }

    AgentIsolationKeyProvider? IIsolationKeyProviderSource.IsolationKeyProvider => this.IsolationKeyProvider;

    /// <inheritdoc />
    public override Task<SendMessageResponse> SendMessageAsync(
        SendMessageRequest request,
        A2ARequestContext? requestContext,
        CancellationToken cancellationToken = default)
    {
        if (A2AIsolationKeyScope.Current.IsResolved)
        {
            return base.SendMessageAsync(request, requestContext, cancellationToken);
        }

        return this.SendMessageWithCapturedKeyAsync(request, requestContext, cancellationToken);
    }

    /// <inheritdoc />
    public override IAsyncEnumerable<StreamResponse> SendStreamingMessageAsync(
        SendMessageRequest request,
        A2ARequestContext? requestContext,
        CancellationToken cancellationToken = default)
    {
        if (A2AIsolationKeyScope.Current.IsResolved)
        {
            return base.SendStreamingMessageAsync(request, requestContext, cancellationToken);
        }

        return this.SendStreamingMessageWithCapturedKeyAsync(request, requestContext, cancellationToken);
    }

    private async Task<SendMessageResponse> SendMessageWithCapturedKeyAsync(
        SendMessageRequest request,
        A2ARequestContext? requestContext,
        CancellationToken cancellationToken)
    {
        string? isolationKey = await this.IsolationKeyProvider
            .GetIsolationKeyAsync(AgentIsolationContext.Empty, cancellationToken)
            .ConfigureAwait(false);
        using (A2AIsolationKeyScope.Push(isolationKey))
        {
            return await base.SendMessageAsync(request, requestContext, cancellationToken).ConfigureAwait(false);
        }
    }

    private async IAsyncEnumerable<StreamResponse> SendStreamingMessageWithCapturedKeyAsync(
        SendMessageRequest request,
        A2ARequestContext? requestContext,
        [EnumeratorCancellation] CancellationToken cancellationToken)
    {
        string? isolationKey = await this.IsolationKeyProvider
            .GetIsolationKeyAsync(AgentIsolationContext.Empty, cancellationToken)
            .ConfigureAwait(false);

        // The base server starts execution on its first iteration, which runs inside this scope.
        using (A2AIsolationKeyScope.Push(isolationKey))
        {
            await foreach (StreamResponse response in base.SendStreamingMessageAsync(request, requestContext, cancellationToken).ConfigureAwait(false))
            {
                yield return response;
            }
        }
    }
}
