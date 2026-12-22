// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Checkpointing;
using Microsoft.Agents.AI.Workflows.InProc;
using Microsoft.Extensions.AI;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Workflows;

internal sealed class WorkflowSession : AgentSession
{
    private readonly Workflow _workflow;

    /// <summary>
    /// The execution environment for this session. Concrete type is required because
    /// <see cref="CreateOrResumeRunAsync"/> uses the internal
    /// <see cref="InProcessExecutionEnvironment.ResumeStreamingInternalAsync"/> API.
    /// </summary>
    private readonly InProcessExecutionEnvironment _inProcEnvironment;

    private readonly bool _includeExceptionDetails;
    private readonly bool _includeWorkflowOutputsInResponse;

    private InMemoryCheckpointManager? _inMemoryCheckpointManager;
    private bool _resumeWithoutNewTurn;
    private WorkflowSessionCheckpointRecovery? _checkpointRecovery;

    /// <summary>
    /// Tracks pending external requests by their workflow-facing request ID.
    /// This mapping enables converting incoming response content back to <see cref="ExternalResponse"/>
    /// when resuming a workflow from a checkpoint.
    /// </summary>
    /// <remarks>
    /// <para>
    /// Entries are added when a <see cref="RequestInfoEvent"/> is received during workflow execution,
    /// and removed after a matching response is processed successfully by the workflow.
    /// </para>
    /// <para>
    /// The number of entries is bounded by the number of outstanding external requests in a single workflow run.
    /// When a session is abandoned, all pending requests are released with the session object.
    /// Request-level timeouts, if needed, should be implemented in the workflow definition itself
    /// (e.g., using a timer racing against an external event).
    /// </para>
    /// </remarks>
    private readonly Dictionary<string, ExternalRequest> _pendingRequests = [];

    internal static bool VerifyCheckpointingConfiguration(IWorkflowExecutionEnvironment executionEnvironment, [NotNullWhen(true)] out InProcessExecutionEnvironment? inProcEnv)
    {
        inProcEnv = null;
        if (executionEnvironment.IsCheckpointingEnabled)
        {
            return false;
        }

        if ((inProcEnv = executionEnvironment as InProcessExecutionEnvironment) == null)
        {
            throw new InvalidOperationException("Cannot use a non-checkpointed execution environment. Implicit checkpointing is supported only for InProcess.");
        }

        return true;
    }

    public WorkflowSession(Workflow workflow, string sessionId, IWorkflowExecutionEnvironment executionEnvironment, bool includeExceptionDetails = false, bool includeWorkflowOutputsInResponse = false)
    {
        this._workflow = Throw.IfNull(workflow);
        this._includeExceptionDetails = includeExceptionDetails;
        this._includeWorkflowOutputsInResponse = includeWorkflowOutputsInResponse;

        IWorkflowExecutionEnvironment env = Throw.IfNull(executionEnvironment);
        if (VerifyCheckpointingConfiguration(env, out InProcessExecutionEnvironment? inProcEnv))
        {
            // We have an InProcessExecutionEnvironment which is not configured for checkpointing. Ensure it has an externalizable checkpoint manager,
            // since we are responsible for maintaining the state.
            env = inProcEnv.WithCheckpointing(this.EnsureExternalizedInMemoryCheckpointing());
        }

        this._inProcEnvironment = env as InProcessExecutionEnvironment
            ?? throw new InvalidOperationException(
                $"WorkflowSession requires an {nameof(InProcessExecutionEnvironment)}, " +
                $"but received {env.GetType().Name}.");

        this.SessionId = Throw.IfNullOrEmpty(sessionId);
        this.ChatHistoryProvider = new WorkflowChatHistoryProvider();
    }

    private CheckpointManager EnsureExternalizedInMemoryCheckpointing()
    {
        return new(this._inMemoryCheckpointManager ??= new());
    }

    public WorkflowSession(Workflow workflow, JsonElement serializedSession, IWorkflowExecutionEnvironment executionEnvironment, bool includeExceptionDetails = false, bool includeWorkflowOutputsInResponse = false, JsonSerializerOptions? jsonSerializerOptions = null)
    {
        this._workflow = Throw.IfNull(workflow);
        this._includeExceptionDetails = includeExceptionDetails;
        this._includeWorkflowOutputsInResponse = includeWorkflowOutputsInResponse;

        IWorkflowExecutionEnvironment env = Throw.IfNull(executionEnvironment);

        JsonMarshaller marshaller = new(jsonSerializerOptions);
        SessionState sessionState = marshaller.Marshal<SessionState>(serializedSession);

        this._inMemoryCheckpointManager = sessionState.CheckpointManager;
        if (this._inMemoryCheckpointManager != null &&
            VerifyCheckpointingConfiguration(env, out InProcessExecutionEnvironment? inProcEnv))
        {
            env = inProcEnv.WithCheckpointing(this.EnsureExternalizedInMemoryCheckpointing());
        }
        else if (this._inMemoryCheckpointManager != null)
        {
            throw new ArgumentException("The session was saved with an externalized checkpoint manager, but the incoming execution environment does not support it.", nameof(executionEnvironment));
        }

        this._inProcEnvironment = env as InProcessExecutionEnvironment
            ?? throw new InvalidOperationException(
                $"WorkflowSession requires an {nameof(InProcessExecutionEnvironment)}, " +
                $"but received {env.GetType().Name}.");

        this.SessionId = sessionState.SessionId;
        this.ChatHistoryProvider = new WorkflowChatHistoryProvider();

        this.LastCheckpoint = sessionState.LastCheckpoint;
        this.StateBag = sessionState.StateBag;
        this._pendingRequests = sessionState.PendingRequests ?? [];
    }

    public CheckpointInfo? LastCheckpoint { get; set; }

    /// <inheritdoc/>
    public override object? GetService(Type serviceType, object? serviceKey = null)
    {
        return base.GetService(serviceType, serviceKey)
            ?? (serviceKey is null && serviceType == typeof(WorkflowSessionCheckpointRecovery)
                ? this._checkpointRecovery ??= new(this)
                : null);
    }

    internal bool TryPrepareCheckpointRecovery(string? checkpointId)
    {
        if (checkpointId is not null)
        {
            _ = Throw.IfNullOrWhitespace(checkpointId);
            this.LastCheckpoint = new CheckpointInfo(this.SessionId, checkpointId);
        }
        else if (this.LastCheckpoint is null)
        {
            return false;
        }

        this._resumeWithoutNewTurn = true;
        return true;
    }

    internal JsonElement Serialize(JsonSerializerOptions? jsonSerializerOptions = null)
    {
        JsonMarshaller marshaller = new(jsonSerializerOptions);
        SessionState info = new(
            this.SessionId,
            this.LastCheckpoint,
            this._inMemoryCheckpointManager,
            this.StateBag,
            this._pendingRequests);

        return marshaller.Marshal(info);
    }

    public AgentResponseUpdate CreateUpdate(string responseId, object raw, params AIContent[] parts)
    {
        Throw.IfNullOrEmpty(parts);

        return new(ChatRole.Assistant, parts)
        {
            CreatedAt = DateTimeOffset.UtcNow,
            MessageId = Guid.NewGuid().ToString("N"),
            Role = ChatRole.Assistant,
            ResponseId = responseId,
            RawRepresentation = raw
        };
    }

    public AgentResponseUpdate CreateUpdate(string responseId, object raw, ChatMessage message, string? executorId = default)
    {
        Throw.IfNull(message);

        return SetExecutorId(new(message.Role, message.Contents)
        {
            AuthorName = message.AuthorName,
            CreatedAt = message.CreatedAt ?? DateTimeOffset.UtcNow,
            MessageId = message.MessageId ?? Guid.NewGuid().ToString("N"),
            ResponseId = responseId,
            RawRepresentation = raw
        }, executorId);
    }

    private static AgentResponseUpdate SetExecutorId(AgentResponseUpdate update, string? executorId)
    {
        if (!string.IsNullOrEmpty(executorId))
        {
            update.AdditionalProperties ??= [];
            update.AdditionalProperties[WorkflowAgentAdditionalProperties.ExecutorId] = executorId;
        }
        return update;
    }

    private async ValueTask<ResumeRunResult> CreateOrResumeRunAsync(List<ChatMessage> messages, CancellationToken cancellationToken = default)
    {
        // The workflow is validated to be a ChatProtocol workflow by the WorkflowHostAgent before creating the session,
        // and does not need to be checked again here.
        if (this.LastCheckpoint is not null)
        {
            // Use the internal resume path that suppresses pending request republishing.
            // WorkflowSession handles pending requests itself by converting matching responses
            // via SendMessagesWithResponseConversionAsync, so event-stream republishing would
            // cause unwanted duplicate events visible to the consumer.
            StreamingRun run =
                await this._inProcEnvironment
                            .ResumeStreamingInternalAsync(this._workflow,
                                               this.LastCheckpoint,
                                               republishPendingEvents: false,
                                               cancellationToken)
                            .ConfigureAwait(false);

            // Process messages: convert response content to ExternalResponse, send regular messages as-is
            ResumeDispatchInfo dispatchInfo = await this.SendMessagesWithResponseConversionAsync(run, messages).ConfigureAwait(false);
            return new ResumeRunResult(run, dispatchInfo);
        }

        StreamingRun newRun = await this._inProcEnvironment
                            .RunStreamingAsync(this._workflow,
                                         messages,
                                         this.SessionId,
                                         cancellationToken)
                            .ConfigureAwait(false);
        return new ResumeRunResult(newRun);
    }

    /// <summary>
    /// Sends messages to the run, converting FunctionResultContent and UserInputResponseContent
    /// to ExternalResponse when there's a matching pending request.
    /// </summary>
    /// <returns>
    /// Structured information about how resume content was dispatched.
    /// </returns>
    private async ValueTask<ResumeDispatchInfo> SendMessagesWithResponseConversionAsync(StreamingRun run, List<ChatMessage> messages)
    {
        List<ChatMessage> regularMessages = [];
        // Responses are deferred until after regular messages are queued so response handlers
        // can merge buffered regular content in the same continuation turn.
        List<(ExternalResponse Response, string RequestId, IReadOnlyList<string> ConsumerExecutorIds)> externalResponses = [];
        bool hasMatchedResponseForStartExecutor = false;

        // Tracks content IDs already matched to pending requests within this invocation,
        // preventing duplicate responses for the same ID from being sent to the workflow engine.
        HashSet<string>? matchedContentIds = null;

        foreach (ChatMessage message in messages)
        {
            List<AIContent> regularContents = [];

            foreach (AIContent content in message.Contents)
            {
                // A host can send back the approval request this session surfaced along with its answer, as the
                // AG-UI hosting does on a resume. The workflow still holds that request, so it is not new input.
                if (content is ToolApprovalRequestContent toolApprovalRequestContent
                    && this.TryGetPendingRequest(toolApprovalRequestContent.RequestId) is not null)
                {
                    continue;
                }

                string? contentId = GetResponseContentId(content);

                // Skip duplicate response content for an already-matched content ID
                if (contentId != null && matchedContentIds?.Contains(contentId) == true)
                {
                    continue;
                }

                if (contentId != null
                    && this.TryGetPendingRequest(contentId) is ExternalRequest pendingRequest)
                {
                    // For intercepted/complex topologies the port may not be registered in the EdgeMap.
                    // Treat unknown port as non-start-executor (conservative): TurnToken will still be sent.
                    IReadOnlyList<string> consumerExecutorIds = [];
                    if (run.TryGetResponsePortExecutorId(pendingRequest.PortInfo.PortId, out string? responseExecutorId)
                        && responseExecutorId is not null)
                    {
                        hasMatchedResponseForStartExecutor |= string.Equals(responseExecutorId, this._workflow.StartExecutorId, StringComparison.Ordinal);
                        consumerExecutorIds = this.GetResponseConsumerExecutorIds(responseExecutorId);
                    }

                    object normalizedResponseContent = this.NormalizeResponseContentForDelivery(content, pendingRequest);
                    externalResponses.Add((
                        pendingRequest.CreateResponse(normalizedResponseContent),
                        pendingRequest.RequestId,
                        consumerExecutorIds));
                    (matchedContentIds ??= new(StringComparer.Ordinal)).Add(contentId);
                }
                else
                {
                    regularContents.Add(content);
                }
            }

            if (regularContents.Count > 0)
            {
                ChatMessage cloned = message.Clone();
                cloned.Contents = regularContents;
                regularMessages.Add(cloned);
            }
        }

        // On a resume, a host can also send back the conversation it already had, as AG-UI clients do on every
        // run. Only the messages after the last assistant message are new input: the earlier ones are already in
        // the workflow, and forwarding them would start another turn while the resumed one continues.
        if (externalResponses.Count > 0)
        {
            int lastAssistantMessage = regularMessages.FindLastIndex(message => message.Role == ChatRole.Assistant);
            if (lastAssistantMessage >= 0)
            {
                regularMessages.RemoveRange(0, lastAssistantMessage + 1);
            }
        }

        // Send regular messages first so response handlers can merge them with responses.
        bool hasRegularMessages = regularMessages.Count > 0;
        if (hasRegularMessages)
        {
            await run.TrySendMessageAsync(regularMessages).ConfigureAwait(false);
        }

        // Send external responses after regular messages.
        bool hasMatchedExternalResponses = false;
        List<MatchedExternalResponse> matchedResponses = [];
        foreach ((ExternalResponse response, string requestId, IReadOnlyList<string> consumerExecutorIds) in externalResponses)
        {
            await run.SendResponseAsync(response).ConfigureAwait(false);
            hasMatchedExternalResponses = true;
            matchedResponses.Add(new(requestId, consumerExecutorIds));
        }

        return new ResumeDispatchInfo(
            hasRegularMessages,
            hasMatchedExternalResponses,
            hasMatchedResponseForStartExecutor,
            matchedResponses);
    }

    private IReadOnlyList<string> GetResponseConsumerExecutorIds(string responseExecutorId)
    {
        if (!this._workflow.Edges.TryGetValue(responseExecutorId, out HashSet<Edge>? outgoingEdges))
        {
            return [];
        }

        return [.. outgoingEdges
            .SelectMany(edge => edge.Data.Connection.SinkIds)
            .Distinct(StringComparer.Ordinal)];
    }

    // Resolves the request payload as an envelope using the request types declared by the
    // workflow's request ports.
    private bool TryGetRequestEnvelope(ExternalRequest request, [NotNullWhen(true)] out IExternalRequestEnvelope? envelope)
        => TryGetRequestEnvelope(request, this._workflow.Ports, out envelope);

    // Returns true and the envelope when the request's port declares a type that implements the
    // envelope contract and the payload deserializes to it; otherwise returns false so the
    // request is delivered as ordinary content.
    internal static bool TryGetRequestEnvelope(ExternalRequest request, IReadOnlyDictionary<string, RequestPort> ports, [NotNullWhen(true)] out IExternalRequestEnvelope? envelope)
    {
        envelope = null;

        Type? concreteType = ResolveEnvelopeType(request.PortInfo, ports);
        if (concreteType is null || !typeof(IExternalRequestEnvelope).IsAssignableFrom(concreteType))
        {
            return false;
        }

        if (!request.TryGetDataAs(concreteType, out object? data) || data is not IExternalRequestEnvelope env)
        {
            return false;
        }

        envelope = env;
        return true;
    }

    // Returns the request type declared by the port that owns the request when it matches the
    // type recorded on the request; otherwise returns null.
    internal static Type? ResolveEnvelopeType(RequestPortInfo portInfo, IReadOnlyDictionary<string, RequestPort> ports)
    {
        if (ports.TryGetValue(portInfo.PortId, out RequestPort? port)
            && portInfo.RequestType.IsMatch(port.Request))
        {
            return port.Request;
        }

        return null;
    }

    /// <summary>
    /// Creates the workflow-facing request content surfaced in response updates.
    /// </summary>
    private AIContent[] CreateRequestContentForDelivery(ExternalRequest request)
    {
        Throw.IfNull(request);

        // If the request payload is a higher-layer envelope (e.g., a declarative
        // ExternalInputRequest), surface its inner FCC/TARC to the host on the wire.
        if (this.TryGetRequestEnvelope(request, out IExternalRequestEnvelope? envelope))
        {
            AIContent? inner = envelope.GetInnerRequestContent();
            AIContent? requestContent = inner switch
            {
                ToolApprovalRequestContent toolApprovalRequest => CloneToolApprovalRequestContent(toolApprovalRequest, request.RequestId),
                FunctionCallContent functionCall => CloneFunctionCallContent(functionCall, request.RequestId),
                _ => null,
            };
            if (requestContent is not null)
            {
                return envelope is IExternalRequestEnvelopeWithContext withContext
                    ? [.. withContext.GetRequestContext(), requestContent]
                    : [requestContent];
            }
        }

        return [request switch
        {
            ExternalRequest externalRequest when externalRequest.TryGetDataAs(out FunctionCallContent? functionCallContent)
                => CloneFunctionCallContent(functionCallContent, externalRequest.RequestId),
            ExternalRequest externalRequest when externalRequest.TryGetDataAs(out ToolApprovalRequestContent? toolApprovalRequestContent)
                => CloneToolApprovalRequestContent(toolApprovalRequestContent, externalRequest.RequestId),
            ExternalRequest externalRequest
                => externalRequest.ToFunctionCall(),
        }];
    }

    /// <summary>
    /// Rewrites workflow-facing response content back to the original agent-owned content ID.
    /// </summary>
    private object NormalizeResponseContentForDelivery(AIContent content, ExternalRequest request)
    {
        // If the request payload is a higher-layer envelope, recover the original
        // CallId/RequestId from the inner content and ask the envelope to wrap the
        // response back into its paired response type for delivery to the request port.
        if (this.TryGetRequestEnvelope(request, out IExternalRequestEnvelope? envelope))
        {
            AIContent? inner = envelope.GetInnerRequestContent();
            AIContent payload = (content, inner) switch
            {
                (FunctionResultContent functionResult, FunctionCallContent functionCall)
                    => CloneFunctionResultContent(functionResult, functionCall.CallId),
                (FunctionResultContent functionResult, ToolApprovalRequestContent toolApprovalRequest)
                    => CloneFunctionResultContent(functionResult, toolApprovalRequest.ToolCall.CallId),
                (ToolApprovalResponseContent toolApprovalResponse, ToolApprovalRequestContent toolApprovalRequest)
                    => CloneToolApprovalResponseContent(toolApprovalResponse, toolApprovalRequest.RequestId),
                _ => content,
            };

            ChatMessage message = new(ChatRole.Tool, [payload]);
            return envelope.CreateResponse([message]);
        }

        switch (content)
        {
            // If we got a FRC, and were expecting a FRC (because the request started out as a FCC, rather than getting converted to
            // on at the WorkflowSession boundary), clone it and send it in.
            case FunctionResultContent functionResultContent when request.TryGetDataAs(out FunctionCallContent? functionCallContent):
                return CloneFunctionResultContent(functionResultContent, functionCallContent.CallId);
            case FunctionResultContent functionResultContent when !request.PortInfo.ResponseType.IsMatchPolymorphic(typeof(FunctionResultContent)):
            {
                object? result = functionResultContent.Result;
                if (result != null)
                {
                    if (request.PortInfo.ResponseType.IsMatchPolymorphic(result.GetType()) || result is PortableValue)
                    {
                        return result;
                    }

                    throw new InvalidOperationException($"Unexpected result type in FunctionResultContent {result.GetType()}; expecting {request.PortInfo.ResponseType}");
                }

                throw new NotSupportedException($"Null result is not supported when using RequestPort with non-AIContent-typed requests. {functionResultContent}");
            }
            case ToolApprovalResponseContent toolApprovalResponseContent when request.TryGetDataAs(out ToolApprovalRequestContent? toolApprovalRequestContent):
                return CloneToolApprovalResponseContent(toolApprovalResponseContent, toolApprovalRequestContent.RequestId);
            default:
                return content;
        }
    }

    /// <summary>
    /// Gets the workflow-facing request ID from response content types.
    /// </summary>
    private static string? GetResponseContentId(AIContent content) => content switch
    {
        FunctionResultContent functionResultContent => functionResultContent.CallId,
        ToolApprovalResponseContent toolApprovalResponseContent => toolApprovalResponseContent.RequestId,
        _ => null
    };

    /// <summary>
    /// Tries to get a pending request by workflow-facing request ID.
    /// </summary>
    private ExternalRequest? TryGetPendingRequest(string requestId) =>
        this._pendingRequests.TryGetValue(requestId, out ExternalRequest? request) ? request : null;

    /// <summary>
    /// Adds a pending request indexed by workflow-facing request ID.
    /// </summary>
    private void AddPendingRequest(string requestId, ExternalRequest request) => this._pendingRequests[requestId] = request;

    /// <summary>
    /// Removes a pending request by workflow-facing request ID.
    /// </summary>
    private void RemovePendingRequest(string requestId) =>
        this._pendingRequests.Remove(requestId);

    internal async
    IAsyncEnumerable<AgentResponseUpdate> InvokeStageAsync(
        [EnumeratorCancellation] CancellationToken cancellationToken = default)
    {
        this.LastResponseId = Guid.NewGuid().ToString("N");
        List<ChatMessage> messages = this.ChatHistoryProvider.GetFromBookmark(this).ToList();

        ResumeRunResult resumeResult =
            await this.CreateOrResumeRunAsync(messages, cancellationToken).ConfigureAwait(false);
        bool resumeWithoutNewTurn = this._resumeWithoutNewTurn;
        this._resumeWithoutNewTurn = false;

#pragma warning disable CA2007 // Analyzer misfiring.
        await using StreamingRun run = resumeResult.Run;
#pragma warning restore CA2007

        ResumeDispatchInfo dispatchInfo = resumeResult.DispatchInfo;
        HashSet<(string ExecutorId, string MessageId)> streamedMessageIds = [];
        bool workflowFailed = false;
        bool hasMatchedExternalResponses = dispatchInfo.MatchedResponses is { Count: > 0 };
        bool hasCheckpointedMatchedResponses = false;
        CheckpointInfo? checkpointAfterResponse = this.LastCheckpoint;
        HashSet<string> deliveredResponseIds = new(StringComparer.Ordinal);
        HashSet<string> matchedConsumerExecutorsInFlight = new(StringComparer.Ordinal);
        bool matchedResponseConsumerCompletedInStep = false;

        // Send a TurnToken to the start executor unless the only activity is an external
        // response directed at the start executor itself (which self-emits a TurnToken via
        // ContinueTurnAsync). Non-start executors (e.g., RequestInfoExecutor) do not emit
        // TurnTokens after processing responses, so the session must always provide one.
        bool shouldSendTurnToken =
            !resumeWithoutNewTurn
            && (!dispatchInfo.HasMatchedExternalResponses
                || !dispatchInfo.HasMatchedResponseForStartExecutor);
        if (shouldSendTurnToken)
        {
            await run.TrySendMessageAsync(new TurnToken(emitEvents: true)).ConfigureAwait(false);
        }

        AgentResponseUpdate CreateObservabilityUpdate(WorkflowEvent evt, string? executorId = default)
            => SetExecutorId(new(ChatRole.Assistant, [])
            {
                CreatedAt = DateTimeOffset.UtcNow,
                MessageId = Guid.NewGuid().ToString("N"),
                Role = ChatRole.Assistant,
                ResponseId = this.LastResponseId,
                RawRepresentation = evt
            }, executorId);

        await foreach (WorkflowEvent evt in run.WatchStreamAsync(blockOnPendingRequest: false, cancellationToken)
                                               .ConfigureAwait(false)
                                               .WithCancellation(cancellationToken))
        {
            switch (evt)
            {
                case AgentResponseUpdateEvent agentUpdate:
                    string? messageId = agentUpdate.Update.MessageId;
                    if (!string.IsNullOrWhiteSpace(messageId))
                    {
                        streamedMessageIds.Add((agentUpdate.ExecutorId, messageId));
                    }
                    yield return agentUpdate.Update;
                    break;

                case RequestInfoEvent requestInfo:
                    AIContent[] requestContent = this.CreateRequestContentForDelivery(requestInfo.Request);

                    // Track the pending request so we can convert incoming responses back to ExternalResponse.
                    // External callers respond using the workflow-facing request ID, which is always RequestId.
                    this.AddPendingRequest(requestInfo.Request.RequestId, requestInfo.Request);

                    AgentResponseUpdate update = this.CreateUpdate(this.LastResponseId, evt, requestContent);
                    yield return update;
                    break;

                case ExecutorInvokedEvent executorInvoked:
                    if (dispatchInfo.MatchedResponses is { Count: > 0 } matchedResponseDispatch)
                    {
                        if (executorInvoked.Data is ExternalResponse externalResponse &&
                            matchedResponseDispatch.Any(response =>
                                string.Equals(response.RequestId, externalResponse.RequestId, StringComparison.Ordinal)))
                        {
                            deliveredResponseIds.Add(externalResponse.RequestId);
                        }

                        // A consumer can handle the wrapped response directly.
                        if (matchedResponseDispatch.Any(response =>
                                deliveredResponseIds.Contains(response.RequestId) &&
                                response.ConsumerExecutorIds.Contains(executorInvoked.ExecutorId, StringComparer.Ordinal)))
                        {
                            matchedConsumerExecutorsInFlight.Add(executorInvoked.ExecutorId);
                        }
                    }

                    yield return CreateObservabilityUpdate(evt);
                    break;

                case ExecutorCompletedEvent executorCompleted:
                    if (matchedConsumerExecutorsInFlight.Remove(executorCompleted.ExecutorId))
                    {
                        matchedResponseConsumerCompletedInStep = true;
                    }

                    yield return CreateObservabilityUpdate(evt);
                    break;

                case WorkflowErrorEvent workflowError:
                    workflowFailed = true;
                    Exception? exception = workflowError.Exception;
                    if (exception is TargetInvocationException tie && tie.InnerException != null)
                    {
                        exception = tie.InnerException;
                    }

                    if (exception != null)
                    {
                        string message = this._includeExceptionDetails
                                       ? exception.Message
                                       : "An error occurred while executing the workflow.";

                        ErrorContent errorContent = new(message);
                        yield return this.CreateUpdate(this.LastResponseId, evt, errorContent);
                    }

                    break;

                case ExecutorFailedEvent executorFailed:
                    workflowFailed = true;
                    // Mirror WorkflowErrorEvent: never expose internal workflow graph
                    // identifiers (executor ID) to the client. Surface the exception
                    // message only when the host opts in via _includeExceptionDetails.
                    Exception? executorException = executorFailed.Data;
                    while (executorException is { InnerException: not null }
                        && (executorException is TargetInvocationException
                            || executorException.GetType().Name == "DeclarativeActionException"))
                    {
                        executorException = executorException.InnerException;
                    }

                    string executorMessage = this._includeExceptionDetails && executorException != null
                        ? executorException.Message
                        : "An error occurred while executing the workflow.";

                    AgentResponseUpdate executorUpdate = this.CreateUpdate(this.LastResponseId, evt, new ErrorContent(executorMessage));
                    yield return executorUpdate;
                    break;

                case SuperStepCompletedEvent stepCompleted:
                    CheckpointInfo? completedCheckpoint = stepCompleted.CompletionInfo?.Checkpoint;
                    if (hasMatchedExternalResponses)
                    {
                        checkpointAfterResponse = completedCheckpoint;
                        if (!workflowFailed &&
                            completedCheckpoint is not null &&
                            !hasCheckpointedMatchedResponses &&
                            dispatchInfo.MatchedResponses is { Count: > 0 } matchedResponses &&
                            matchedResponseConsumerCompletedInStep)
                        {
                            // Retire responses only after their downstream executor has checkpointed successfully.
                            hasCheckpointedMatchedResponses = true;
                            foreach (MatchedExternalResponse response in matchedResponses)
                            {
                                this.RemovePendingRequest(response.RequestId);
                            }
                        }

                        if (!workflowFailed && hasCheckpointedMatchedResponses && completedCheckpoint is not null)
                        {
                            // Keep successful progress if a later workflow step fails.
                            this.LastCheckpoint = completedCheckpoint;
                        }

                        matchedConsumerExecutorsInFlight.Clear();
                        matchedResponseConsumerCompletedInStep = false;
                    }
                    else
                    {
                        this.LastCheckpoint = completedCheckpoint;
                    }
                    yield return CreateObservabilityUpdate(evt);
                    break;

                case AgentResponseEvent agentResponse:
                    // Under Futures.EnableAgentResponseOutputTaggingAndFiltering=true, mirror
                    // AgentResponseUpdateEvent's behavior: always forward, regardless of the
                    // _includeWorkflowOutputsInResponse host flag / "intermediate" tag. Under
                    // the legacy default, keep today's behavior — gated by the include flag.
                    if (!Futures.EnableAgentResponseOutputTaggingAndFiltering && !this._includeWorkflowOutputsInResponse)
                    {
                        yield return CreateObservabilityUpdate(evt, agentResponse.ExecutorId);
                        break;
                    }

                    // Either EnableAgentResponseOutputTaggingAndFiltering -- so yield the Response
                    // regardless of whether it is tagged "intermediate" or whether the
                    // _includeWorkflowOutputInResponse flag is set. Reason being: The user specifies
                    // exclusion of an event by enabling filtering and then _not_ marking an Executor
                    // as an output executor.
                    bool emittedMessage = false;
                    bool suppressedStreamedMessage = false;
                    foreach (ChatMessage message in agentResponse.Response.Messages)
                    {
                        string? completedMessageId = message.MessageId;
                        bool messageWasStreamed =
                            !string.IsNullOrWhiteSpace(completedMessageId)
                            && streamedMessageIds.Contains((agentResponse.ExecutorId, completedMessageId));
                        if (messageWasStreamed)
                        {
                            suppressedStreamedMessage = true;
                            continue;
                        }

                        emittedMessage = true;
                        yield return this.CreateUpdate(this.LastResponseId, evt, message, agentResponse.ExecutorId);
                    }
                    if (!emittedMessage && suppressedStreamedMessage)
                    {
                        // Preserve the completion event for observability after its correlated
                        // streamed content has already been forwarded.
                        yield return CreateObservabilityUpdate(evt, agentResponse.ExecutorId);
                    }
                    break;

                case WorkflowOutputEvent output:
                    IEnumerable<ChatMessage>? updateMessages = output.Data switch
                    {
                        IEnumerable<ChatMessage> chatMessages => chatMessages,
                        ChatMessage chatMessage => [chatMessage],
                        _ => null
                    };
                    IEnumerable<AIContent>? updateContents = output.Data switch
                    {
                        string text => [new TextContent(text)],
                        AIContent content => [content],
                        IEnumerable<AIContent> contents => contents,
                        _ => null
                    };

                    // Workflow outputs with response-compatible payloads are forwarded when the
                    // host requests all workflow outputs, or when this executor is an explicit
                    // output source for the workflow.
                    if (updateMessages == null
                        && updateContents == null)
                    {
                        yield return CreateObservabilityUpdate(evt);
                        break;
                    }

                    bool includeTerminalOutput = this._workflow.IsTerminalOutput(output.ExecutorId);
                    if (!this._includeWorkflowOutputsInResponse
                        && !includeTerminalOutput)
                    {
                        yield return CreateObservabilityUpdate(evt);
                        break;
                    }

                    foreach (ChatMessage message in this._includeWorkflowOutputsInResponse ? updateMessages ?? [] : [])
                    {
                        yield return this.CreateUpdate(this.LastResponseId, evt, message);
                    }
                    if (updateContents is not null
                        && (this._includeWorkflowOutputsInResponse || includeTerminalOutput))
                    {
                        AIContent[] contents = [.. updateContents];
                        if (contents.Length > 0)
                        {
                            yield return this.CreateUpdate(this.LastResponseId, evt, contents);
                        }
                    }
                    break;

                default:
                    // Emit all other workflow events for observability (DevUI, logging, etc.)
                    yield return CreateObservabilityUpdate(evt);
                    break;
            }
        }

        if (!workflowFailed && dispatchInfo.MatchedResponses is { Count: > 0 } completedResponses)
        {
            this.LastCheckpoint = checkpointAfterResponse;
            foreach (MatchedExternalResponse response in completedResponses)
            {
                this.RemovePendingRequest(response.RequestId);
            }
        }
    }

    public string? LastResponseId { get; set; }

    public string SessionId { get; }

    /// <inheritdoc/>
    public WorkflowChatHistoryProvider ChatHistoryProvider { get; }

    /// <summary>
    /// Captures the outcome of creating or resuming a workflow run,
    /// indicating what types of messages were sent during resume.
    /// </summary>
    private readonly struct ResumeRunResult
    {
        /// <summary>The streaming run that was created or resumed.</summary>
        public StreamingRun Run { get; }

        /// <summary>How resume-time content was dispatched into the workflow runtime.</summary>
        public ResumeDispatchInfo DispatchInfo { get; }

        public ResumeRunResult(StreamingRun run, ResumeDispatchInfo dispatchInfo = default)
        {
            this.Run = Throw.IfNull(run);
            this.DispatchInfo = dispatchInfo;
        }
    }

    /// <summary>
    /// Captures how resumed input was split across regular-message and external-response delivery paths.
    /// </summary>
    private readonly struct ResumeDispatchInfo
    {
        public ResumeDispatchInfo(
            bool hasRegularMessages,
            bool hasMatchedExternalResponses,
            bool hasMatchedResponseForStartExecutor,
            IReadOnlyList<MatchedExternalResponse>? matchedResponses = null)
        {
            this.HasRegularMessages = hasRegularMessages;
            this.HasMatchedExternalResponses = hasMatchedExternalResponses;
            this.HasMatchedResponseForStartExecutor = hasMatchedResponseForStartExecutor;
            this.MatchedResponses = matchedResponses;
        }

        public bool HasRegularMessages { get; }

        public bool HasMatchedExternalResponses { get; }

        public bool HasMatchedResponseForStartExecutor { get; }

        public IReadOnlyList<MatchedExternalResponse>? MatchedResponses { get; }
    }

    private readonly record struct MatchedExternalResponse(string RequestId, IReadOnlyList<string> ConsumerExecutorIds);

    /// <summary>
    /// Clones a <see cref="FunctionCallContent"/> with a workflow-facing call ID.
    /// </summary>
    private static FunctionCallContent CloneFunctionCallContent(FunctionCallContent content, string callId)
    {
        FunctionCallContent clone = new(callId, content.Name, content.Arguments)
        {
            Exception = content.Exception,
            InformationalOnly = content.InformationalOnly,
        };

        return CopyContentMetadata(content, clone);
    }

    /// <summary>
    /// Clones a <see cref="FunctionResultContent"/> with an agent-owned call ID.
    /// </summary>
    private static FunctionResultContent CloneFunctionResultContent(FunctionResultContent content, string callId)
    {
        FunctionResultContent clone = new(callId, content.Result)
        {
            Exception = content.Exception,
        };

        return CopyContentMetadata(content, clone);
    }

    /// <summary>
    /// Clones a <see cref="ToolApprovalRequestContent"/> with a workflow-facing request ID.
    /// </summary>
    private static ToolApprovalRequestContent CloneToolApprovalRequestContent(ToolApprovalRequestContent content, string id)
    {
        ToolApprovalRequestContent clone = new(id, content.ToolCall);
        return CopyContentMetadata(content, clone);
    }

    /// <summary>
    /// Clones a <see cref="ToolApprovalResponseContent"/> with an agent-owned request ID.
    /// </summary>
    private static ToolApprovalResponseContent CloneToolApprovalResponseContent(ToolApprovalResponseContent content, string id)
    {
        ToolApprovalResponseContent clone = new(id, content.Approved, content.ToolCall)
        {
            Reason = content.Reason,
        };

        return CopyContentMetadata(content, clone);
    }

    /// <summary>
    /// Copies shared <see cref="AIContent"/> metadata to a cloned content instance.
    /// </summary>
    private static TContent CopyContentMetadata<TContent>(AIContent source, TContent target)
        where TContent : AIContent
    {
        target.AdditionalProperties = source.AdditionalProperties;
        target.Annotations = source.Annotations;
        target.RawRepresentation = source.RawRepresentation;
        return target;
    }

    internal sealed class SessionState(
        string sessionId,
        CheckpointInfo? lastCheckpoint,
        InMemoryCheckpointManager? checkpointManager = null,
        AgentSessionStateBag? stateBag = null,
        Dictionary<string, ExternalRequest>? pendingRequests = null)
    {
        public string SessionId { get; } = sessionId;
        public CheckpointInfo? LastCheckpoint { get; } = lastCheckpoint;
        public InMemoryCheckpointManager? CheckpointManager { get; } = checkpointManager;
        public AgentSessionStateBag StateBag { get; } = stateBag ?? new();
        public Dictionary<string, ExternalRequest>? PendingRequests { get; } = pendingRequests;
    }
}
