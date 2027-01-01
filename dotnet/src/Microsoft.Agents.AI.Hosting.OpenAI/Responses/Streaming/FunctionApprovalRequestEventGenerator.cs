// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Text.Json;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Models;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hosting.OpenAI.Responses.Streaming;

/// <summary>
/// A generator for streaming events from function approval request content.
/// This is a non-standard DevUI extension for human-in-the-loop scenarios.
/// </summary>
internal sealed class ToolApprovalRequestEventGenerator(
        IdGenerator idGenerator,
        SequenceNumber seq,
        int outputIndex,
        JsonSerializerOptions jsonSerializerOptions) : StreamingEventGenerator
{
    public override bool IsSupported(AIContent content) => false;

    public override IEnumerable<StreamingResponseEvent> ProcessContent(AIContent content)
    {
        if (content is not ToolApprovalRequestContent approvalRequest)
        {
            throw new InvalidOperationException("ToolApprovalRequestEventGenerator only supports ToolApprovalRequestContent.");
        }

        FunctionCallInfo functionCallInfo;
        MCPApprovalRequestItemResource? mcpApprovalItem = null;
        switch (approvalRequest.ToolCall)
        {
            case FunctionCallContent { InformationalOnly: false } functionCall:
                functionCallInfo = new FunctionCallInfo
                {
                    Id = functionCall.CallId,
                    Name = functionCall.Name,
                    // DevUI requires an arguments object. Represent a no-argument call as an empty object
                    // so its response can pass the same strict wire validation as calls with arguments.
                    Arguments = SerializeArgumentsObject(functionCall.Arguments, jsonSerializerOptions)
                };
                break;

            case McpServerToolCallContent mcpCall:
                JsonElement mcpArguments = SerializeArgumentsObject(mcpCall.Arguments, jsonSerializerOptions);
                string serverLabel = mcpCall.ServerName ?? string.Empty;
                functionCallInfo = new FunctionCallInfo
                {
                    Id = mcpCall.CallId,
                    Name = mcpCall.Name,
                    ServerLabel = serverLabel,
                    Arguments = mcpArguments
                };
                // Only MCP approvals have a standard OpenAI Responses output item type.
                mcpApprovalItem = new MCPApprovalRequestItemResource
                {
                    Id = approvalRequest.RequestId,
                    ServerLabel = serverLabel,
                    Name = mcpCall.Name,
                    Arguments = mcpArguments.GetRawText()
                };
                break;

            default:
                yield break;
        }

        if (mcpApprovalItem is not null)
        {
            yield return new StreamingOutputItemAdded
            {
                SequenceNumber = seq.Increment(),
                OutputIndex = outputIndex,
                Item = mcpApprovalItem
            };
        }

        yield return new StreamingFunctionApprovalRequested
        {
            SequenceNumber = seq.Increment(),
            OutputIndex = outputIndex,
            RequestId = approvalRequest.RequestId,
            ItemId = mcpApprovalItem?.Id ?? idGenerator.GenerateMessageId(),
            FunctionCall = functionCallInfo
        };

        if (mcpApprovalItem is not null)
        {
            yield return new StreamingOutputItemDone
            {
                SequenceNumber = seq.Increment(),
                OutputIndex = outputIndex,
                Item = mcpApprovalItem
            };
        }
    }

    public override IEnumerable<StreamingResponseEvent> Complete() => [];

    internal static JsonElement SerializeArgumentsObject(
        IDictionary<string, object?>? arguments,
        JsonSerializerOptions jsonSerializerOptions) =>
        JsonSerializer.SerializeToElement(
            arguments ?? new Dictionary<string, object?>(),
            jsonSerializerOptions.GetTypeInfo(typeof(IDictionary<string, object?>)));
}
