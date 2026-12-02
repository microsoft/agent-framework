// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Generic;
using System.Runtime.CompilerServices;
using System.Threading;
using System.Threading.Tasks;
using A2A;
using Microsoft.Extensions.Logging;

namespace Microsoft.Agents.AI.Hosting.A2A;

/// <summary>
/// Hosts an A2A agent that sends and streams messages without creating tasks.
/// </summary>
/// <param name="handler">The handler that runs the agent and produces message replies.</param>
/// <param name="logger">The logger used by the A2A server.</param>
/// <param name="options">The server options, or <see langword="null"/> to use the SDK defaults.</param>
/// <param name="keyProvider">Optional isolation key provider captured for direct non-HTTP invocations.</param>
/// <remarks>
/// Retrieving, listing, canceling, or subscribing to tasks returns
/// <see cref="A2AErrorCode.UnsupportedOperation"/>. Sending or streaming a message that refers to a task
/// returns the same error before the agent runs or a stream opens. A message can still use a context ID
/// to continue a conversation without a task.
/// </remarks>
internal sealed class MessageOnlyA2AServer(
    IAgentHandler handler,
    ILogger<A2AServer> logger,
    A2AServerOptions? options,
    AgentIsolationKeyProvider? keyProvider = null)
    : A2AServer(handler, NoTaskStore.Instance, new ChannelEventNotifier(), logger, options), IIsolationKeyProviderSource
{
    public AgentIsolationKeyProvider? IsolationKeyProvider => keyProvider;
    /// <inheritdoc />
    public override Task<SendMessageResponse> SendMessageAsync(SendMessageRequest request, A2ARequestContext? requestContext, CancellationToken cancellationToken = default)
    {
        RejectTaskReferences(request.Message);
        if (keyProvider is null || A2AIsolationKeyScope.Current.IsResolved)
        {
            return base.SendMessageAsync(request, requestContext, cancellationToken);
        }

        return this.SendMessageWithCapturedKeyAsync(request, requestContext, cancellationToken);
    }

    /// <inheritdoc />
    public override IAsyncEnumerable<StreamResponse> SendStreamingMessageAsync(SendMessageRequest request, A2ARequestContext? requestContext, CancellationToken cancellationToken = default)
    {
        // Validate before the binding starts the event stream.
        RejectTaskReferences(request.Message);
        if (keyProvider is null || A2AIsolationKeyScope.Current.IsResolved)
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
        string? isolationKey = await keyProvider!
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
        string? isolationKey = await keyProvider!
            .GetIsolationKeyAsync(AgentIsolationContext.Empty, cancellationToken)
            .ConfigureAwait(false);
        using (A2AIsolationKeyScope.Push(isolationKey))
        {
            await foreach (StreamResponse response in base.SendStreamingMessageAsync(request, requestContext, cancellationToken).ConfigureAwait(false))
            {
                yield return response;
            }
        }
    }

    /// <inheritdoc />
    public override Task<AgentTask> GetTaskAsync(GetTaskRequest request, A2ARequestContext? requestContext, CancellationToken cancellationToken = default)
    {
        return Task.FromException<AgentTask>(CreateTaskNotSupportedException());
    }

    /// <inheritdoc />
    public override Task<ListTasksResponse> ListTasksAsync(ListTasksRequest request, A2ARequestContext? requestContext, CancellationToken cancellationToken = default)
    {
        return Task.FromException<ListTasksResponse>(CreateTaskNotSupportedException());
    }

    /// <inheritdoc />
    public override Task<AgentTask> CancelTaskAsync(CancelTaskRequest request, A2ARequestContext? requestContext, CancellationToken cancellationToken = default)
    {
        return Task.FromException<AgentTask>(CreateTaskNotSupportedException());
    }

    /// <inheritdoc />
    public override IAsyncEnumerable<StreamResponse> SubscribeToTaskAsync(SubscribeToTaskRequest request, A2ARequestContext? requestContext, CancellationToken cancellationToken = default)
    {
        throw CreateTaskNotSupportedException();
    }

    private static void RejectTaskReferences(Message? message)
    {
        if (!string.IsNullOrEmpty(message?.TaskId) || message?.ReferenceTaskIds is { Count: > 0 })
        {
            throw CreateTaskNotSupportedException();
        }
    }

    private static A2AException CreateTaskNotSupportedException()
    {
        return new A2AException("Task operations are not supported by the message-only server.", A2AErrorCode.UnsupportedOperation);
    }

    /// <summary>
    /// Satisfies the SDK's task-store requirement without storing tasks. Lookups report no task
    /// because the SDK checks for one even when publishing a standalone message. All other
    /// store operations fail with <see cref="A2AErrorCode.UnsupportedOperation"/>.
    /// </summary>
    private sealed class NoTaskStore : ITaskStore
    {
        public static NoTaskStore Instance { get; } = new();

        /// <inheritdoc />
        public Task<AgentTask?> GetTaskAsync(string taskId, CancellationToken cancellationToken = default)
        {
            return Task.FromResult<AgentTask?>(null);
        }

        /// <inheritdoc />
        public Task SaveTaskAsync(string taskId, AgentTask task, CancellationToken cancellationToken = default)
        {
            return Task.FromException(CreateTaskNotSupportedException());
        }

        /// <inheritdoc />
        public Task DeleteTaskAsync(string taskId, CancellationToken cancellationToken = default)
        {
            return Task.FromException(CreateTaskNotSupportedException());
        }

        /// <inheritdoc />
        public Task<ListTasksResponse> ListTasksAsync(ListTasksRequest request, CancellationToken cancellationToken = default)
        {
            return Task.FromException<ListTasksResponse>(CreateTaskNotSupportedException());
        }
    }
}
