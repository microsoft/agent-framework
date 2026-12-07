// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Models;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hosting.OpenAI.Responses.Converters;

/// <summary>
/// Converts stored <see cref="ItemResource"/> objects back to <see cref="ChatMessage"/> objects
/// for injecting conversation history into agent execution.
/// </summary>
internal static class ItemResourceConversions
{
    /// <summary>
    /// Converts a sequence of <see cref="ItemResource"/> items to a list of <see cref="ChatMessage"/> objects.
    /// Only converts message, function call/result, and MCP call/approval items. Other item types are skipped.
    /// </summary>
    public static List<ChatMessage> ToChatMessages(IEnumerable<ItemResource> items)
    {
        var messages = new List<ChatMessage>();
        IList<ItemResource> itemsList = items as IList<ItemResource> ?? items.ToList();

        // Collect approval request IDs that already have a stored response so orphaned
        // MCP approval requests are skipped when seeding history without a session store.
        HashSet<string>? answeredApprovalIds = null;
        HashSet<string>? userMessageApprovalResponseIds = null;
        foreach (ItemResource item in itemsList)
        {
            if (item is ResponsesUserMessageItemResource userMsg)
            {
                foreach (ItemContent content in userMsg.Content)
                {
                    if (content is ItemContentFunctionApprovalResponse approval)
                    {
                        (answeredApprovalIds ??= new(StringComparer.Ordinal)).Add(approval.RequestId);
                        (userMessageApprovalResponseIds ??= new(StringComparer.Ordinal)).Add(approval.RequestId);
                    }
                }
            }
            else if (item is MCPApprovalResponseItemResource { ApprovalRequestId.Length: > 0 } mcpApprovalResponse)
            {
                (answeredApprovalIds ??= new(StringComparer.Ordinal)).Add(mcpApprovalResponse.ApprovalRequestId);
            }
        }

        Dictionary<string, McpServerToolCallContent>? replayedMcpApprovalCalls = null;

        foreach (var item in itemsList)
        {
            switch (item)
            {
                case ResponsesUserMessageItemResource userMsg:
                    messages.Add(new ChatMessage(ChatRole.User, ConvertContents(userMsg.Content)));
                    break;

                case ResponsesAssistantMessageItemResource assistantMsg:
                    messages.Add(new ChatMessage(ChatRole.Assistant, ConvertContents(assistantMsg.Content)));
                    break;

                case ResponsesSystemMessageItemResource systemMsg:
                    messages.Add(new ChatMessage(ChatRole.System, ConvertContents(systemMsg.Content)));
                    break;

                case ResponsesDeveloperMessageItemResource developerMsg:
                    messages.Add(new ChatMessage(new ChatRole("developer"), ConvertContents(developerMsg.Content)));
                    break;

                case FunctionToolCallItemResource funcCall:
                    var arguments = ParseArguments(funcCall.Arguments);
                    messages.Add(new ChatMessage(ChatRole.Assistant,
                    [
                        new FunctionCallContent(funcCall.CallId, funcCall.Name, arguments)
                    ]));
                    break;

                case FunctionToolCallOutputItemResource funcOutput:
                    messages.Add(new ChatMessage(ChatRole.Tool,
                    [
                        new FunctionResultContent(funcOutput.CallId, funcOutput.Output)
                    ]));
                    break;

                case MCPApprovalRequestItemResource mcpApproval:
                    if (answeredApprovalIds?.Contains(mcpApproval.Id) != true ||
                        string.IsNullOrWhiteSpace(mcpApproval.Id) ||
                        string.IsNullOrWhiteSpace(mcpApproval.Name))
                    {
                        break;
                    }

                    // The mcp_approval_request spec item carries a single id field; MEAI reuses it as
                    // both the McpServerToolCallContent.CallId and ToolApprovalRequestContent.RequestId.
                    McpServerToolCallContent mcpApprovalCall = new(
                        mcpApproval.Id,
                        mcpApproval.Name,
                        mcpApproval.ServerLabel ?? string.Empty)
                    {
                        Arguments = ParseArguments(mcpApproval.Arguments)
                    };
                    (replayedMcpApprovalCalls ??= new(StringComparer.Ordinal))[mcpApproval.Id] = mcpApprovalCall;
                    messages.Add(new ChatMessage(ChatRole.Assistant,
                    [
                        new ToolApprovalRequestContent(mcpApproval.Id, mcpApprovalCall)
                    ]));
                    break;

                case MCPApprovalResponseItemResource { ApprovalRequestId.Length: > 0 } mcpApprovalResponse:
                    // Skip when the same decision was already replayed from a user message's
                    // ItemContentFunctionApprovalResponse, or when no matching request was replayed.
                    if (userMessageApprovalResponseIds?.Contains(mcpApprovalResponse.ApprovalRequestId) == true ||
                        replayedMcpApprovalCalls is null ||
                        !replayedMcpApprovalCalls.TryGetValue(mcpApprovalResponse.ApprovalRequestId, out McpServerToolCallContent? matchedCall))
                    {
                        break;
                    }

                    messages.Add(new ChatMessage(ChatRole.User,
                    [
                        new ToolApprovalResponseContent(
                            mcpApprovalResponse.ApprovalRequestId,
                            mcpApprovalResponse.Approve ?? false,
                            matchedCall)
                        {
                            Reason = mcpApprovalResponse.Reason
                        }
                    ]));
                    break;

                case MCPCallItemResource mcpCall:
                    if (string.IsNullOrWhiteSpace(mcpCall.Id) || string.IsNullOrWhiteSpace(mcpCall.Name))
                    {
                        break;
                    }

                    // MEAI places both the MCP tool call and its result in the same assistant message.
                    List<AIContent> mcpCallContents =
                    [
                        new McpServerToolCallContent(
                            mcpCall.Id,
                            mcpCall.Name,
                            mcpCall.ServerLabel ?? string.Empty)
                        {
                            Arguments = ParseArguments(mcpCall.Arguments)
                        }
                    ];

                    if (mcpCall.Error is not null || mcpCall.Output is not null)
                    {
                        mcpCallContents.Add(new McpServerToolResultContent(mcpCall.Id)
                        {
                            Outputs =
                            [
                                mcpCall.Error is not null
                                    ? new ErrorContent(mcpCall.Error)
                                    : new TextContent(mcpCall.Output!)
                            ]
                        });
                    }

                    messages.Add(new ChatMessage(ChatRole.Assistant, mcpCallContents));
                    break;

                    // Skip all other item types (reasoning, executor_action, web_search, etc.)
                    // They are not relevant for conversation context.
            }
        }

        return messages;
    }

    private static List<AIContent> ConvertContents(List<ItemContent> contents)
    {
        var result = new List<AIContent>();
        foreach (var content in contents)
        {
            var aiContent = ItemContentConverter.ToAIContent(content);
            if (aiContent is not null)
            {
                result.Add(aiContent);
            }
        }

        return result;
    }

    private static Dictionary<string, object?>? ParseArguments(string? argumentsJson)
    {
        if (string.IsNullOrEmpty(argumentsJson))
        {
            return null;
        }

        try
        {
            using var doc = JsonDocument.Parse(argumentsJson);
            if (doc.RootElement.ValueKind != JsonValueKind.Object)
            {
                return null;
            }

            var result = new Dictionary<string, object?>();
            foreach (var property in doc.RootElement.EnumerateObject())
            {
                result[property.Name] = property.Value.ValueKind switch
                {
                    JsonValueKind.String => property.Value.GetString(),
                    JsonValueKind.Number => property.Value.GetDouble(),
                    JsonValueKind.True => true,
                    JsonValueKind.False => false,
                    JsonValueKind.Null => null,
                    _ => property.Value.GetRawText()
                };
            }

            return result;
        }
        catch (JsonException)
        {
            return null;
        }
    }
}
