// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Generic;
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
    /// Only converts message, function call/result, and MCP call items. Historical approval items and
    /// other non-conversational item types are skipped.
    /// </summary>
    public static List<ChatMessage> ToChatMessages(IEnumerable<ItemResource> items)
    {
        var messages = new List<ChatMessage>();

        foreach (var item in items)
        {
            switch (item)
            {
                case ResponsesUserMessageItemResource userMsg:
                    List<AIContent> userContents = ConvertContents(userMsg.Content);
                    if (userContents.Count > 0 || userMsg.Content.Count == 0)
                    {
                        messages.Add(new ChatMessage(ChatRole.User, userContents));
                    }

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
                            Arguments = ParseMcpArguments(mcpCall.Arguments)
                        }
                    ];

                    if (mcpCall.Error is not null || mcpCall.Output is not null)
                    {
                        List<AIContent> outputs = [];
                        if (mcpCall.Output is not null)
                        {
                            outputs.Add(new TextContent(mcpCall.Output));
                        }

                        if (mcpCall.Error is not null)
                        {
                            outputs.Add(new ErrorContent(mcpCall.Error));
                        }

                        mcpCallContents.Add(new McpServerToolResultContent(mcpCall.Id)
                        {
                            Outputs = outputs
                        });
                    }

                    messages.Add(new ChatMessage(ChatRole.Assistant, mcpCallContents));
                    break;

                    // Skip historical MCP approval request/response items (approval authority belongs to
                    // AgentSession; replaying historical pairs into a fresh session would cause
                    // ApprovalResponseBindingChatClient to drop the decision while leaving the request
                    // orphaned) and all other non-conversational item types (reasoning, executor_action, etc.).
            }
        }

        return messages;
    }

    private static List<AIContent> ConvertContents(List<ItemContent> contents)
    {
        var result = new List<AIContent>();
        foreach (var content in contents)
        {
            // Historical approval responses stored in conversation items cannot authorize execution
            // when seeding a fresh session and would be dropped by ApprovalResponseBindingChatClient.
            if (content is ItemContentFunctionApprovalResponse)
            {
                continue;
            }

            var aiContent = ItemContentConverter.ToAIContent(content);
            if (aiContent is not null)
            {
                result.Add(aiContent);
            }
        }

        return result;
    }

    private static Dictionary<string, object?>? ParseMcpArguments(string? argumentsJson)
    {
        if (string.IsNullOrEmpty(argumentsJson))
        {
            return null;
        }

        try
        {
            using var doc = JsonDocument.Parse(argumentsJson);
            return doc.RootElement.ValueKind == JsonValueKind.Object
                ? ItemContentConverter.ToFunctionArguments(doc.RootElement)
                : null;
        }
        catch (JsonException)
        {
            return null;
        }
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
