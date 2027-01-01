// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Models;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hosting.OpenAI.Responses.Streaming;

/// <summary>
/// A generator for streaming events from function approval response content.
/// This is a non-standard DevUI extension for human-in-the-loop scenarios.
/// </summary>
internal sealed class ToolApprovalResponseEventGenerator(
        IdGenerator idGenerator,
        SequenceNumber seq,
        int outputIndex) : StreamingEventGenerator
{
    public override bool IsSupported(AIContent content) => false;

    public override IEnumerable<StreamingResponseEvent> ProcessContent(AIContent content)
    {
        if (content is not ToolApprovalResponseContent approvalResponse)
        {
            throw new InvalidOperationException("ToolApprovalResponseEventGenerator only supports ToolApprovalResponseContent.");
        }

        string itemId = idGenerator.GenerateMessageId();

        // Only MCP approval responses have a standard OpenAI Responses output item type.
        MCPApprovalResponseItemResource? mcpApprovalResponseItem = approvalResponse.ToolCall is McpServerToolCallContent
            ? new MCPApprovalResponseItemResource
            {
                Id = itemId,
                ApprovalRequestId = approvalResponse.RequestId,
                Approve = approvalResponse.Approved,
                Reason = approvalResponse.Reason
            }
            : null;

        if (mcpApprovalResponseItem is not null)
        {
            yield return new StreamingOutputItemAdded
            {
                SequenceNumber = seq.Increment(),
                OutputIndex = outputIndex,
                Item = mcpApprovalResponseItem
            };
        }

        yield return new StreamingFunctionApprovalResponded
        {
            SequenceNumber = seq.Increment(),
            OutputIndex = outputIndex,
            RequestId = approvalResponse.RequestId,
            Approved = approvalResponse.Approved,
            ItemId = itemId
        };

        if (mcpApprovalResponseItem is not null)
        {
            yield return new StreamingOutputItemDone
            {
                SequenceNumber = seq.Increment(),
                OutputIndex = outputIndex,
                Item = mcpApprovalResponseItem
            };
        }
    }

    public override IEnumerable<StreamingResponseEvent> Complete() => [];
}
