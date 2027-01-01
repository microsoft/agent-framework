// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Models;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hosting.OpenAI.Responses.Streaming;

/// <summary>
/// A generator for streaming events from MCP tool results, combining the stashed
/// <see cref="McpServerToolCallContent"/> with its <see cref="McpServerToolResultContent"/>
/// into a single <see cref="MCPCallItemResource"/> matching the OpenAI <c>mcp_call</c> spec type.
/// </summary>
internal sealed class McpCallEventGenerator(
        SequenceNumber seq,
        int outputIndex,
        JsonSerializerOptions jsonSerializerOptions,
        Dictionary<string, McpServerToolCallContent> pendingMcpCalls) : StreamingEventGenerator
{
    public override bool IsSupported(AIContent content) => false;

    public override IEnumerable<StreamingResponseEvent> ProcessContent(AIContent content)
    {
        if (content is not McpServerToolResultContent mcpResult)
        {
            throw new InvalidOperationException("McpCallEventGenerator only supports McpServerToolResultContent.");
        }

        if (!pendingMcpCalls.Remove(mcpResult.CallId, out McpServerToolCallContent? associatedCall))
        {
            yield break;
        }

        MCPCallItemResource item = CreateItemResource(associatedCall, mcpResult, jsonSerializerOptions);
        yield return new StreamingOutputItemAdded
        {
            SequenceNumber = seq.Increment(),
            OutputIndex = outputIndex,
            Item = item
        };

        yield return new StreamingOutputItemDone
        {
            SequenceNumber = seq.Increment(),
            OutputIndex = outputIndex,
            Item = item
        };
    }

    public override IEnumerable<StreamingResponseEvent> Complete() => [];

    internal static MCPCallItemResource CreateItemResource(
        McpServerToolCallContent call,
        McpServerToolResultContent? result,
        JsonSerializerOptions jsonSerializerOptions)
    {
        string? output = null;
        string? error = null;

        if (result is not null)
        {
            List<ErrorContent>? errors = result.Outputs?.OfType<ErrorContent>().ToList();
            List<AIContent>? nonErrorOutputs = result.Outputs?.Where(static o => o is not ErrorContent).ToList();

            if (errors is { Count: > 0 })
            {
                error = string.Join("\n", errors.Select(static e => e.Message ?? string.Empty));
                output = nonErrorOutputs is { Count: > 0 } ? ConvertOutputsToText(nonErrorOutputs) : null;
            }
            else
            {
                output = ConvertOutputsToText(nonErrorOutputs);
            }
        }

        return new MCPCallItemResource
        {
            // Preserve the provider call ID so replayed mcp_call items keep their original CallId.
            Id = call.CallId,
            ServerLabel = call.ServerName ?? string.Empty,
            Name = call.Name,
            Arguments = call.Arguments is not null
                ? JsonSerializer.Serialize(
                    call.Arguments,
                    jsonSerializerOptions.GetTypeInfo(typeof(IDictionary<string, object?>)))
                : "{}",
            Output = output,
            Error = error
        };
    }

    private static string ConvertOutputsToText(IList<AIContent>? outputs)
    {
        if (outputs is not { Count: > 0 })
        {
            return string.Empty;
        }

        return string.Join(
            "\n",
            outputs.Select(static output => output switch
            {
                TextContent text => text.Text,
                DataContent data => data.Uri,
                UriContent uri => uri.Uri.ToString(),
                _ => output.ToString()
            }));
    }
}
