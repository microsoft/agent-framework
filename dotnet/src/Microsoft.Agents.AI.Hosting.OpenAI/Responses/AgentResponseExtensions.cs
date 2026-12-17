// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Text.Json;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Converters;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Models;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Streaming;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hosting.OpenAI.Responses;

/// <summary>
/// Extension methods for converting agent responses to Response models.
/// </summary>
internal static class AgentResponseExtensions
{
    private static ChatRole s_DeveloperRole => new("developer");

    /// <summary>
    /// Converts an AgentResponse to a Response model.
    /// </summary>
    /// <param name="agentResponse">The agent response to convert.</param>
    /// <param name="request">The original create response request.</param>
    /// <param name="context">The agent invocation context.</param>
    /// <returns>A Response model.</returns>
    public static Response ToResponse(
        this AgentResponse agentResponse,
        CreateResponse request,
        AgentInvocationContext context)
    {
        List<ItemResource> output = [];

        // Add a reasoning item if reasoning is configured in the request
        if (request.Reasoning != null)
        {
            output.Add(new ReasoningItemResource
            {
                Id = context.IdGenerator.GenerateReasoningId(),
                Status = null
            });
        }

        IList<AIContent>?[] messageContents = new IList<AIContent>?[agentResponse.Messages.Count];
        for (int i = 0; i < agentResponse.Messages.Count; i++)
        {
            messageContents[i] = agentResponse.Messages[i].Contents;
        }

        var suppressionTracker = new InformationalFunctionCallTracker();
        HashSet<(int ListIndex, int ContentIndex)>? suppressedResults = suppressionTracker.EvaluateBatch(
            messageContents,
            isEndOfStream: true);

        Dictionary<string, McpServerToolCallContent> pendingMcpCalls = new(StringComparer.Ordinal);
        for (int i = 0; i < agentResponse.Messages.Count; i++)
        {
            output.AddRange(ToItemResourceCore(
                agentResponse.Messages[i],
                context.IdGenerator,
                context.JsonSerializerOptions,
                pendingMcpCalls,
                listIndex: i,
                suppressedResults));
        }

        foreach (McpServerToolCallContent pendingCall in pendingMcpCalls.Values)
        {
            output.Add(McpCallEventGenerator.CreateItemResource(
                pendingCall,
                result: null,
                context.JsonSerializerOptions));
        }

        return new Response
        {
            Agent = request.Agent?.ToAgentId(),
            Background = request.Background,
            Conversation = request.Conversation ?? (context.ConversationId != null ? new ConversationReference { Id = context.ConversationId } : null),
            CreatedAt = (agentResponse.CreatedAt ?? DateTimeOffset.UtcNow).ToUnixTimeSeconds(),
            Error = null,
            Id = context.ResponseId,
            Instructions = request.Instructions,
            Logprobs = request.Logprobs,
            MaxOutputTokens = request.MaxOutputTokens,
            MaxToolCalls = request.MaxToolCalls,
            Metadata = request.Metadata is IReadOnlyDictionary<string, string> metadata ? new Dictionary<string, string>(metadata) : [],
            Model = request.Model,
            Output = output,
            ParallelToolCalls = request.ParallelToolCalls ?? true,
            PreviousResponseId = request.PreviousResponseId,
            Prompt = request.Prompt,
            PromptCacheKey = request.PromptCacheKey,
            Reasoning = request.Reasoning,
            SafetyIdentifier = request.SafetyIdentifier,
            ServiceTier = request.ServiceTier,
            Status = ResponseStatus.Completed,
            Store = request.Store ?? true,
            Temperature = request.Temperature ?? 1.0,
            Text = request.Text,
            ToolChoice = request.ToolChoice,
            Tools = [.. request.Tools ?? []],
            TopLogprobs = request.TopLogprobs,
            TopP = request.TopP ?? 1.0,
            Truncation = request.Truncation,
            Usage = agentResponse.Usage.ToResponseUsage(),
#pragma warning disable CS0618 // Type or member is obsolete
            User = request.User,
#pragma warning restore CS0618 // Type or member is obsolete
        };
    }

    /// <summary>
    /// Converts a ChatMessage to ItemResource objects.
    /// </summary>
    /// <param name="message">The chat message to convert.</param>
    /// <param name="idGenerator">The ID generator to use for creating IDs.</param>
    /// <param name="jsonSerializerOptions">The JSON serializer options to use.</param>
    /// <returns>An enumerable of ItemResource objects.</returns>
    public static IEnumerable<ItemResource> ToItemResource(this ChatMessage message, IdGenerator idGenerator, JsonSerializerOptions jsonSerializerOptions)
    {
        var suppressionTracker = new InformationalFunctionCallTracker();
        HashSet<(int ListIndex, int ContentIndex)>? suppressedResults = suppressionTracker.EvaluateBatch(
            [message.Contents],
            isEndOfStream: true);

        Dictionary<string, McpServerToolCallContent> pendingMcpCalls = new(StringComparer.Ordinal);
        foreach (ItemResource item in ToItemResourceCore(message, idGenerator, jsonSerializerOptions, pendingMcpCalls, listIndex: 0, suppressedResults))
        {
            yield return item;
        }

        foreach (McpServerToolCallContent pendingCall in pendingMcpCalls.Values)
        {
            yield return McpCallEventGenerator.CreateItemResource(
                pendingCall,
                result: null,
                jsonSerializerOptions);
        }
    }

    private static IEnumerable<ItemResource> ToItemResourceCore(
        ChatMessage message,
        IdGenerator idGenerator,
        JsonSerializerOptions jsonSerializerOptions,
        Dictionary<string, McpServerToolCallContent> pendingMcpCalls,
        int listIndex,
        HashSet<(int ListIndex, int ContentIndex)>? suppressedResults)
    {
        List<ItemContent> contents = [];
        for (int contentIndex = 0; contentIndex < message.Contents.Count; contentIndex++)
        {
            AIContent content = message.Contents[contentIndex];
            switch (content)
            {
                case FunctionCallContent { InformationalOnly: true }:
                case ToolApprovalRequestContent { ToolCall: FunctionCallContent { InformationalOnly: true } }:
                    // Server-executed calls are notifications rather than client execution requests,
                    // so they must not be emitted as OpenAI Responses function_call items.
                    break;
                case FunctionCallContent functionCallContent:
                    yield return functionCallContent.ToFunctionToolCallItemResource(idGenerator.GenerateFunctionCallId(), jsonSerializerOptions);
                    break;
                case FunctionResultContent when suppressedResults?.Contains((listIndex, contentIndex)) == true:
                    // Omit results paired with a suppressed server-executed function call.
                    break;
                case FunctionResultContent functionResultContent:
                    yield return functionResultContent.ToFunctionToolCallOutputItemResource(
                        idGenerator.GenerateFunctionOutputId());
                    break;
                case McpServerToolCallContent mcpCall:
                    pendingMcpCalls[mcpCall.CallId] = mcpCall;
                    break;
                case McpServerToolResultContent mcpResult:
                    if (pendingMcpCalls.Remove(mcpResult.CallId, out McpServerToolCallContent? associatedCall))
                    {
                        yield return McpCallEventGenerator.CreateItemResource(
                            associatedCall,
                            mcpResult,
                            jsonSerializerOptions);
                    }

                    break;
                case ToolApprovalRequestContent { ToolCall: McpServerToolCallContent mcpApprovalCall } approvalRequest:
                    yield return new MCPApprovalRequestItemResource
                    {
                        Id = approvalRequest.RequestId,
                        ServerLabel = mcpApprovalCall.ServerName ?? string.Empty,
                        Name = mcpApprovalCall.Name,
                        Arguments = ToolApprovalRequestEventGenerator.SerializeArgumentsObject(
                            mcpApprovalCall.Arguments,
                            jsonSerializerOptions).GetRawText()
                    };
                    break;
                case ToolApprovalResponseContent { ToolCall: McpServerToolCallContent } approvalResponse:
                    yield return new MCPApprovalResponseItemResource
                    {
                        Id = idGenerator.GenerateMessageId(),
                        ApprovalRequestId = approvalResponse.RequestId,
                        Approve = approvalResponse.Approved,
                        Reason = approvalResponse.Reason
                    };
                    break;
                default:
                    if (ItemContentConverter.ToItemContent(content) is { } itemContent)
                    {
                        contents.Add(itemContent);
                    }

                    break;
            }
        }

        if (contents.Count > 0)
        {
            List<ItemContent> contentArray = contents;
            string messageId = idGenerator.GenerateMessageId();

            yield return
                message.Role == ChatRole.User ? new ResponsesUserMessageItemResource
                {
                    Id = messageId,
                    Status = ResponsesMessageItemResourceStatus.Completed,
                    Content = contentArray
                } :
                message.Role == ChatRole.System ? new ResponsesSystemMessageItemResource
                {
                    Id = messageId,
                    Status = ResponsesMessageItemResourceStatus.Completed,
                    Content = contentArray
                } :
                message.Role == s_DeveloperRole ? new ResponsesDeveloperMessageItemResource
                {
                    Id = messageId,
                    Status = ResponsesMessageItemResourceStatus.Completed,
                    Content = contentArray
                } :
                new ResponsesAssistantMessageItemResource
                {
                    Id = messageId,
                    Status = ResponsesMessageItemResourceStatus.Completed,
                    Content = contentArray
                };
        }
    }

    /// <summary>
    /// Converts FunctionCallContent to a FunctionToolCallItemResource.
    /// </summary>
    /// <param name="functionCallContent">The function call content to convert.</param>
    /// <param name="id">The ID to assign to the resource.</param>
    /// <param name="jsonSerializerOptions">The JSON serializer options to use.</param>
    /// <returns>A FunctionToolCallItemResource.</returns>
    public static FunctionToolCallItemResource ToFunctionToolCallItemResource(
        this FunctionCallContent functionCallContent,
        string id,
        JsonSerializerOptions jsonSerializerOptions)
    {
        return new FunctionToolCallItemResource
        {
            Id = id,
            Status = FunctionToolCallItemResourceStatus.Completed,
            CallId = functionCallContent.CallId,
            Name = functionCallContent.Name,
            Arguments = JsonSerializer.Serialize(functionCallContent.Arguments, jsonSerializerOptions.GetTypeInfo(typeof(IDictionary<string, object?>)))
        };
    }

    /// <summary>
    /// Converts FunctionResultContent to a FunctionToolCallOutputItemResource.
    /// </summary>
    /// <param name="functionResultContent">The function result content to convert.</param>
    /// <param name="id">The ID to assign to the resource.</param>
    /// <returns>A FunctionToolCallOutputItemResource.</returns>
    public static FunctionToolCallOutputItemResource ToFunctionToolCallOutputItemResource(
        this FunctionResultContent functionResultContent,
        string id)
    {
        var output = functionResultContent.Exception is not null
            ? $"{functionResultContent.Exception.GetType().Name}(\"{functionResultContent.Exception.Message}\")"
            : $"{functionResultContent.Result?.ToString() ?? "(null)"}";
        return new FunctionToolCallOutputItemResource
        {
            Id = id,
            Status = FunctionToolCallOutputItemResourceStatus.Completed,
            CallId = functionResultContent.CallId,
            Output = output
        };
    }

    /// <summary>
    /// Converts an InputMessage to ItemResource objects.
    /// </summary>
    /// <param name="inputMessage">The input message to convert.</param>
    /// <param name="idGenerator">The ID generator to use for creating IDs.</param>
    /// <returns>An enumerable of ItemResource objects.</returns>
    public static IEnumerable<ItemResource> ToItemResource(this InputMessage inputMessage, IdGenerator idGenerator)
    {
        // Convert InputMessageContent to ItemContent array
        List<ItemContent> contentArray = inputMessage.Content.ToItemContents();

        // Generate a message ID
        string messageId = idGenerator.GenerateMessageId();

        // Create the appropriate message type based on role
        ChatRole role = new(inputMessage.Role.Value);
        yield return
            role == ChatRole.User ? new ResponsesUserMessageItemResource
            {
                Id = messageId,
                Status = ResponsesMessageItemResourceStatus.Completed,
                Content = contentArray
            } :
            role == ChatRole.System ? new ResponsesSystemMessageItemResource
            {
                Id = messageId,
                Status = ResponsesMessageItemResourceStatus.Completed,
                Content = contentArray
            } :
            role == s_DeveloperRole ? new ResponsesDeveloperMessageItemResource
            {
                Id = messageId,
                Status = ResponsesMessageItemResourceStatus.Completed,
                Content = contentArray
            } :
            new ResponsesAssistantMessageItemResource
            {
                Id = messageId,
                Status = ResponsesMessageItemResourceStatus.Completed,
                Content = contentArray
            };
    }

    /// <summary>
    /// Converts UsageDetails to ResponseUsage.
    /// </summary>
    /// <param name="usage">The usage details to convert.</param>
    /// <returns>A ResponseUsage object with zeros if usage is null.</returns>
    public static ResponseUsage ToResponseUsage(this UsageDetails? usage)
    {
        if (usage == null)
        {
            return ResponseUsage.Zero;
        }

        var cachedTokens = usage.AdditionalCounts?.TryGetValue("InputTokenDetails.CachedTokenCount", out var cachedInputToken) ?? false
            ? (int)cachedInputToken
            : 0;
        var reasoningTokens =
            usage.AdditionalCounts?.TryGetValue("OutputTokenDetails.ReasoningTokenCount", out var reasoningToken) ?? false
                ? (int)reasoningToken
                : 0;

        return new ResponseUsage
        {
            InputTokens = (int)(usage.InputTokenCount ?? 0),
            InputTokensDetails = new InputTokensDetails { CachedTokens = cachedTokens },
            OutputTokens = (int)(usage.OutputTokenCount ?? 0),
            OutputTokensDetails = new OutputTokensDetails { ReasoningTokens = reasoningTokens },
            TotalTokens = (int)(usage.TotalTokenCount ?? 0)
        };
    }
}
