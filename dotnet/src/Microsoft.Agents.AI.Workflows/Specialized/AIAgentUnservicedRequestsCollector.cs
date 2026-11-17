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
    private readonly AIAgentPendingRequests _requests = new();

    public Task SubmitAsync(AIAgentPendingRequests pendingRequests, IWorkflowContext context, CancellationToken cancellationToken)
    {
        List<Task> tasks = [];
        foreach (var request in this._requests.ToArray())
        {
            if (request.Request is ToolApprovalRequestContent approval && userInputHandler is not null &&
                pendingRequests.TryAdd(approval))
            {
                tasks.Add(userInputHandler.ProcessRequestContentAsync(approval.RequestId, approval, context, cancellationToken).AsTask());
            }
            else if (request.Request is FunctionCallContent call && functionCallHandler is not null &&
                pendingRequests.TryAdd(call))
            {
                tasks.Add(functionCallHandler.ProcessRequestContentAsync(call.CallId, call, context, cancellationToken).AsTask());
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
                if (!this._requests.TryAdd(userInputRequest))
                {
                    throw new InvalidOperationException($"ToolApprovalRequestContent with duplicate RequestId: {userInputRequest.RequestId}");
                }
            }
            else if (content is ToolApprovalResponseContent userInputResponse)
            {
                // If the set of messages somehow already has a corresponding user input response, remove it.
                _ = this._requests.TryRemove(userInputResponse);
            }
            else if (content is FunctionCallContent functionCall)
            {
                // For function calls, we emit an event to notify the workflow.
                //
                // possibility 1: this will be handled inline by the agent abstraction
                // possibility 2: this will not be handled inline by the agent abstraction
                if (functionCallFilter == null || functionCallFilter(functionCall))
                {
                    if (!this._requests.TryAdd(functionCall))
                    {
                        throw new InvalidOperationException($"FunctionCallContent with duplicate CallId: {functionCall.CallId}");
                    }
                }
            }
            else if (content is FunctionResultContent functionResult)
            {
                _ = this._requests.TryRemove(functionResult);
            }
        }
    }
}
