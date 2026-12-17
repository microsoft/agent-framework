// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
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
internal sealed class IsolationKeyCapturingA2AServer : A2AServer, IA2AIsolationPolicy
{
    private readonly Func<CancellationToken, ValueTask<string?>> _resolveFallbackKeyAsync;
    private readonly IsolationKeyProvider? _overrideKeyProvider;

    public IsolationKeyCapturingA2AServer(
        IAgentHandler handler,
        ITaskStore taskStore,
        ChannelEventNotifier notifier,
        ILogger<A2AServer> logger,
        Func<CancellationToken, ValueTask<string?>> resolveFallbackKeyAsync,
        IsolationKeyProvider? overrideKeyProvider = null,
        A2AServerOptions? options = null)
        : base(handler, taskStore, notifier, logger, options)
    {
        ArgumentNullException.ThrowIfNull(resolveFallbackKeyAsync);

        this._resolveFallbackKeyAsync = resolveFallbackKeyAsync;
        this._overrideKeyProvider = overrideKeyProvider;
    }

    bool IA2AIsolationPolicy.IsIsolationDisabled => false;

    IsolationKeyProvider? IA2AIsolationPolicy.OverrideKeyProvider => this._overrideKeyProvider;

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

        return A2AIsolationKeyScope.ExecuteWithCapturedKeyAsync(
            this._resolveFallbackKeyAsync,
            () => base.SendMessageAsync(request, requestContext, cancellationToken),
            cancellationToken);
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

        return A2AIsolationKeyScope.ExecuteStreamingWithCapturedKeyAsync(
            this._resolveFallbackKeyAsync,
            () => base.SendStreamingMessageAsync(request, requestContext, cancellationToken),
            cancellationToken);
    }
}
