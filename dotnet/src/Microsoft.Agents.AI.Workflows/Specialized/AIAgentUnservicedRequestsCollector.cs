// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Workflows.Specialized;

internal sealed class AIAgentUnservicedRequestsCollector(AIContentExternalHandler<ToolApprovalRequestContent, ToolApprovalResponseContent>? userInputHandler,
                                                         AIContentExternalHandler<FunctionCallContent, FunctionResultContent>? functionCallHandler)
{
    private readonly Dictionary<string, ToolApprovalRequestContent> _userInputRequests = [];
    private readonly Dictionary<string, FunctionCallContent> _functionCalls = [];
    private readonly List<AIContent> _requestsInOrder = [];

    public Task SubmitAsync(IWorkflowContext context, CancellationToken cancellationToken)
    {
        List<Task> tasks = [];
        for (int order = 0; order < this._requestsInOrder.Count; order++)
        {
            AIContent content = this._requestsInOrder[order];
            if (content is ToolApprovalRequestContent approval && userInputHandler is not null &&
                this._userInputRequests.TryGetValue(approval.RequestId, out var pendingApproval) &&
                ReferenceEquals(approval, pendingApproval))
            {
                tasks.Add(userInputHandler.ProcessRequestContentAsync(approval.RequestId, approval, context, order, cancellationToken).AsTask());
            }
            else if (content is FunctionCallContent call && functionCallHandler is not null &&
                this._functionCalls.TryGetValue(call.CallId, out var pendingCall) &&
                ReferenceEquals(call, pendingCall))
            {
                tasks.Add(functionCallHandler.ProcessRequestContentAsync(call.CallId, call, context, order, cancellationToken).AsTask());
            }
        }

        return Task.WhenAll(tasks);
    }

    public void ProcessAgentResponseUpdate(AgentResponseUpdate update, Func<FunctionCallContent, bool>? functionCallFilter = null)
        => this.ProcessAIContents(update.Contents, functionCallFilter);

    public void ProcessAgentResponse(AgentResponse response)
        => this.ProcessAIContents(response.Messages.SelectMany(message => message.Contents));

    public void ProcessAIContents(IEnumerable<AIContent> contents, Func<FunctionCallContent, bool>? functionCallFilter = null)
    {
        foreach (AIContent content in contents)
        {
            if (content is ToolApprovalRequestContent userInputRequest)
            {
                if (this._userInputRequests.ContainsKey(userInputRequest.RequestId))
                {
                    throw new InvalidOperationException($"ToolApprovalRequestContent with duplicate RequestId: {userInputRequest.RequestId}");
                }

                // It is an error to simultaneously have multiple outstanding user input requests with the same ID.
                this._userInputRequests.Add(userInputRequest.RequestId, userInputRequest);
                this._requestsInOrder.Add(userInputRequest);
            }
            else if (content is ToolApprovalResponseContent userInputResponse)
            {
                // If the set of messages somehow already has a corresponding user input response, remove it.
                _ = this._userInputRequests.Remove(userInputResponse.RequestId);
            }
            else if (content is FunctionCallContent functionCall)
            {
                // For function calls, we emit an event to notify the workflow.
                //
                // possibility 1: this will be handled inline by the agent abstraction
                // possibility 2: this will not be handled inline by the agent abstraction
                if (functionCallFilter == null || functionCallFilter(functionCall))
                {
                    if (this._functionCalls.ContainsKey(functionCall.CallId))
                    {
                        throw new InvalidOperationException($"FunctionCallContent with duplicate CallId: {functionCall.CallId}");
                    }

                    this._functionCalls.Add(functionCall.CallId, functionCall);
                    this._requestsInOrder.Add(functionCall);
                }
            }
            else if (content is FunctionResultContent functionResult)
            {
                _ = this._functionCalls.Remove(functionResult.CallId);
            }
        }
    }
}
