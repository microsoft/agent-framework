// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Text;
using System.Text.Json;
using Azure.AI.AgentServer.Responses;
using Azure.AI.AgentServer.Responses.Models;
using Microsoft.Extensions.AI;
using OpenAI.Chat;
using OpenAI.Responses;
using ChatMessage = Microsoft.Extensions.AI.ChatMessage;
using MeaiTextContent = Microsoft.Extensions.AI.TextContent;

namespace Microsoft.Agents.AI.Foundry.Hosting;

/// <summary>
/// Converts Responses Server SDK input types to agent-framework <see cref="ChatMessage"/> types.
/// </summary>
internal static class InputConverter
{
    private static readonly UTF8Encoding s_strictUtf8 = new(encoderShouldEmitUTF8Identifier: false, throwOnInvalidBytes: true);

    /// <summary>
    /// Converts the SDK <see cref="CreateResponseOptions"/> request input items into a list of <see cref="ChatMessage"/>.
    /// </summary>
    /// <param name="request">The create response request from the SDK.</param>
    /// <param name="stateBag">Optional session state bag carrying the tool-approval id mapping.</param>
    /// <returns>A list of chat messages representing the request input.</returns>
    public static List<ChatMessage> ConvertInputToMessages(CreateResponseOptions request, AgentSessionStateBag? stateBag = null)
    {
        var messages = new List<ChatMessage>();

        foreach (var item in request.GetInputExpanded())
        {
            var message = ConvertInputItemToMessage(item, stateBag);
            if (message is not null)
            {
                messages.Add(message);
            }
        }

        return messages;
    }

    private static void AppendRejectedMcpApprovalResult(
        List<ChatMessage> messages,
        string approvalRequestId,
        AgentSessionStateBag? stateBag)
    {
        const string RejectionResult =
            "Tool call invocation was rejected by the approver and must not be retried.";
        if (ToolApprovalIdMap.ResolveEntry(stateBag, approvalRequestId) is not
            {
                Approved: false,
                McpServerLabel: not null
            } entry)
        {
            return;
        }

        AIContent result = entry.IsMcpToolCall
            ? new McpServerToolResultContent(entry.CallId)
            {
                Outputs = [new ErrorContent(RejectionResult)]
            }
            : new FunctionResultContent(entry.CallId, RejectionResult);
        messages.Add(new ChatMessage(ChatRole.Tool, [result]));
    }

    /// <summary>
    /// Converts resolved SDK <see cref="ResponseItem"/> input items into <see cref="ChatMessage"/> instances.
    /// </summary>
    /// <param name="items">The resolved input items from the SDK context.</param>
    /// <param name="stateBag">Optional session state bag carrying the tool-approval id mapping.</param>
    /// <returns>A list of chat messages.</returns>
    public static List<ChatMessage> ConvertItemsToMessages(IReadOnlyList<ResponseItem> items, AgentSessionStateBag? stateBag = null)
    {
        var messages = new List<ChatMessage>();

        foreach (var item in items)
        {
            var message = ConvertInputItemToMessage(item, stateBag);
            if (message is not null)
            {
                messages.Add(message);
            }
        }

        return messages;
    }

    /// <summary>
    /// Converts resolved SDK <see cref="ResponseItem"/> history items into <see cref="ChatMessage"/> instances.
    /// </summary>
    /// <param name="items">The resolved history items from the SDK context.</param>
    /// <param name="stateBag">Optional session state bag carrying the tool-approval id mapping.</param>
    /// <returns>A list of chat messages.</returns>
    public static List<ChatMessage> ConvertOutputItemsToMessages(IReadOnlyList<ResponseItem> items, AgentSessionStateBag? stateBag = null)
    {
        var messages = new List<ChatMessage>();

        foreach (var item in items)
        {
            if (item is McpToolCallItem mcpCall)
            {
                AppendMcpCallMessages(messages, mcpCall, stateBag);
                continue;
            }

            var message = ConvertOutputItemToMessage(item, stateBag);
            if (message is not null)
            {
                messages.Add(message);
            }

            if (item is McpToolCallApprovalResponseItem { Approved: false } approvalResponse)
            {
                AppendRejectedMcpApprovalResult(messages, approvalResponse.ApprovalRequestId, stateBag);
            }
        }

        return messages;
    }

    /// <summary>
    /// Creates <see cref="ChatOptions"/> from the SDK request properties.
    /// </summary>
    /// <param name="request">The create response request.</param>
    /// <param name="agentRawRepresentationFactory">
    /// The factory the agent carries on its own <see cref="ChatOptions"/>, if any, so a request that has
    /// to set one of its own can run it rather than replace it.
    /// </param>
    /// <param name="hostingOptions">
    /// How this container was configured. When it allows the agent's own service to store responses,
    /// the setting is left exactly as the container configured it.
    /// </param>
    /// <returns>A configured <see cref="ChatOptions"/> instance.</returns>
    public static ChatOptions ConvertToChatOptions(
        CreateResponseOptions request,
        Func<IChatClient, object?>? agentRawRepresentationFactory = null,
        FoundryResponsesServerOptions? hostingOptions = null)
    {
        var options = new ChatOptions
        {
            Temperature = request.Temperature,
            TopP = request.TopP,
            MaxOutputTokens = request.MaxOutputTokenCount,
            // Note: We intentionally do NOT set ModelId from request.Model here.
            // The hosted agent already has its own model configured, and passing
            // the client-provided model would override it (causing failures when
            // clients send placeholder values like "hosted-agent").
        };

        if (hostingOptions?.InferenceStoredOutputAllowed is true)
        {
            // The container opted into keeping its own recording, so nothing here touches the setting,
            // not even to pass the agent's own factory along: leaving it unset lets ChatClientAgent fall
            // back to the agent's untouched.
            return options;
        }

        // The caller's own store flag is not carried across, this setting is the responsibility of the hosted agent implementation.
        DisableStoredOutput(
            options,
            agentRawRepresentationFactory,
            includeReasoningEncryptedContent: hostingOptions?.ExcludeReasoningEncryptedContent is not true);

        return options;
    }

    /// <summary>
    /// Installs a factory on <paramref name="options"/> that turns storage off on the request the agent's
    /// chat client is about to build.
    /// </summary>
    /// <param name="options">The chat options for this run.</param>
    /// <param name="agentRawRepresentationFactory">
    /// The factory the agent carries on its own <see cref="ChatOptions"/>, if any. It is invoked here and
    /// its result is what gets the setting, because <c>ChatClientAgent</c> chains the two by taking the
    /// agent's only when the request's returns null. A request factory that always answers would
    /// otherwise drop whatever the container configured.
    /// </param>
    /// <param name="includeReasoningEncryptedContent">
    /// Whether to ask for the encrypted form of the reasoning tokens, which is what keeps reasoning
    /// usable across turns while storage is off.
    /// </param>
    /// <remarks>
    /// Both OpenAI request shapes carry the setting, so a chat client speaking either protocol is
    /// covered. Anything else is a request type with no notion of storing a response, and is handed back
    /// untouched.
    /// </remarks>
    private static void DisableStoredOutput(
        ChatOptions options,
        Func<IChatClient, object?>? agentRawRepresentationFactory,
        bool includeReasoningEncryptedContent)
    {
        options.RawRepresentationFactory = chatClient =>
        {
            switch (agentRawRepresentationFactory?.Invoke(chatClient))
            {
                case CreateResponseOptions responseOptions:
                    return LocalDisableStoredOutput(responseOptions, includeReasoningEncryptedContent);

                case ChatCompletionOptions completionOptions:
                    completionOptions.StoredOutputEnabled = false;
                    return completionOptions;

                case { } configuredByTheAgent:
                    return configuredByTheAgent;

                default:
                    return LocalDisableStoredOutput(new CreateResponseOptions(), includeReasoningEncryptedContent);
            }
        };

        static CreateResponseOptions LocalDisableStoredOutput(CreateResponseOptions responseOptions, bool includeReasoningEncryptedContent)
        {
            responseOptions.StoredOutputEnabled = false;

            if (includeReasoningEncryptedContent &&
                !responseOptions.IncludedProperties.Contains(IncludedResponseProperty.ReasoningEncryptedContent))
            {
                responseOptions.IncludedProperties.Add(IncludedResponseProperty.ReasoningEncryptedContent);
            }

            return responseOptions;
        }
    }

    private static ChatMessage? ConvertInputItemToMessage(ResponseItem item, AgentSessionStateBag? stateBag)
    {
        return item switch
        {
            MessageResponseItem msg => ConvertMessageItem(msg),
            FunctionCallOutputResponseItem funcOutput => ConvertFunctionCallOutput(funcOutput),
            FunctionCallResponseItem funcCall => ConvertFunctionToolCall(funcCall),
            McpToolCallApprovalRequestItem approvalRequest => ConvertMcpApprovalRequest(
                approvalRequest.Id,
                approvalRequest.ServerLabel,
                approvalRequest.ToolName,
                approvalRequest.ToolArguments?.ToString(),
                stateBag),
            McpToolCallApprovalResponseItem approvalResponse => ConvertMcpApprovalResponse(
                approvalResponse.ApprovalRequestId,
                approvalResponse.Approved,
                stateBag,
                recordDecision: true),
            ComputerCallResponseItem computerCall => ComputerToolItemConverter.ToChatMessage(computerCall),
            ComputerCallOutputResponseItem computerCallOutput => ComputerToolItemConverter.ToChatMessage(computerCallOutput),
            ReferenceResponseItem => null,
            _ => null
        };
    }

    private static ChatMessage ConvertMessageItem(MessageResponseItem msg)
    {
        var role = ConvertMessageRole(msg.Role);
        var contents = new List<AIContent>();

        foreach (var content in msg.Content)
        {
            switch (content.Kind)
            {
                case ResponseContentPartKind.InputText:
                case ResponseContentPartKind.OutputText:
                    contents.Add(new MeaiTextContent(content.Text));
                    break;
                case ResponseContentPartKind.Refusal:
                    contents.Add(new MeaiTextContent($"[Refusal: {content.Refusal}]"));
                    break;
                case ResponseContentPartKind.InputImage:
                    AppendImageContent(contents, content.InputImageUri, content.InputImageFileId);
                    break;
                case ResponseContentPartKind.InputFile:
                    AppendFileContent(
                        contents,
                        content.InputFileUri,
                        content.InputFileBytes,
                        content.InputFileBytesMediaType,
                        content.InputFileId,
                        content.InputFilename);
                    break;
                case ResponseContentPartKind.Unknown:
                    AppendUnknownContentPart(contents, content);
                    break;
            }
        }

        if (contents.Count == 0)
        {
            contents.Add(new MeaiTextContent(string.Empty));
        }

        return new ChatMessage(role, contents);
    }

    private static void AppendUnknownContentPart(List<AIContent> contents, ResponseContentPart content)
    {
#pragma warning disable SCME0001
        if (!content.Patch.TryGetValue("$.type"u8, out string? partType))
        {
            return;
        }

        switch (partType)
        {
            case "text":
            case "summary_text":
                if (content.Patch.TryGetValue("$.text"u8, out string? text) && text is not null)
                {
                    contents.Add(new MeaiTextContent(text));
                }

                break;

            case "reasoning_text":
                if (content.Patch.TryGetValue("$.text"u8, out string? reasoningText) && reasoningText is not null)
                {
                    contents.Add(new TextReasoningContent(reasoningText));
                }

                break;

            case "computer_screenshot":
                _ = content.Patch.TryGetValue("$.image_url"u8, out string? imageUrl);
                _ = content.Patch.TryGetValue("$.file_id"u8, out string? fileId);
                AppendImageContent(contents, imageUrl, fileId);
                break;
        }
#pragma warning restore SCME0001
    }

    private static ChatMessage ConvertFunctionCallOutput(FunctionCallOutputResponseItem funcOutput)
    {
        return new ChatMessage(
            ChatRole.Tool,
            [new FunctionResultContent(funcOutput.CallId, funcOutput.FunctionOutput ?? string.Empty)]);
    }

    [UnconditionalSuppressMessage("Trimming", "IL2026", Justification = "Deserializing function call arguments from SDK input.")]
    [UnconditionalSuppressMessage("AOT", "IL3050", Justification = "Deserializing function call arguments from SDK input.")]
    private static ChatMessage ConvertFunctionToolCall(FunctionCallResponseItem funcCall)
    {
        IDictionary<string, object?>? arguments = null;
        string? rawArguments = funcCall.FunctionArguments?.ToString();
        if (rawArguments is not null)
        {
            try
            {
                arguments = JsonSerializer.Deserialize<Dictionary<string, object?>>(rawArguments);
            }
            catch (JsonException)
            {
                arguments = new Dictionary<string, object?> { ["_raw"] = rawArguments };
            }
        }

        return new ChatMessage(
            ChatRole.Assistant,
            [new FunctionCallContent(funcCall.CallId, funcCall.FunctionName, arguments)]);
    }

    /// <summary>
    /// Converts an inbound <c>mcp_approval_request</c> wire item (from history replay
    /// or fresh-input) to a <see cref="ToolApprovalRequestContent"/> wrapping
    /// the original function or MCP tool call.
    /// </summary>
    private static ChatMessage ConvertMcpApprovalRequest(
        string id,
        string serverLabel,
        string name,
        string? arguments,
        AgentSessionStateBag? stateBag)
    {
        var entry = ToolApprovalIdMap.ResolveEntry(stateBag, id);
        string? publicToolName = entry?.McpToolName ?? entry?.Name;
        if (entry is not { AfRequestId: string requestId }
            || !string.Equals(publicToolName, name, StringComparison.Ordinal)
            || entry.Arguments != arguments
            || (entry.McpServerLabel is not null
                && !string.Equals(entry.McpServerLabel, serverLabel, StringComparison.Ordinal)))
        {
            throw new InvalidOperationException(
                $"Approval mapping for wire id '{id}' does not match the replayed approval request.");
        }

        return new ChatMessage(
            ChatRole.Assistant,
            [new ToolApprovalRequestContent(requestId, CreateApprovalToolCall(entry, arguments))]);
    }

    /// <summary>
    /// Converts an inbound <c>mcp_approval_response</c> wire item to a
    /// <see cref="ToolApprovalResponseContent"/>. Looks up the original
    /// <see cref="FunctionCallContent"/> via <see cref="ToolApprovalIdMap"/> so the
    /// reconstructed response carries the original tool name, call id, and arguments.
    /// </summary>
    /// <exception cref="InvalidOperationException">
    /// Thrown when no mapping is recorded for <paramref name="approvalRequestId"/>.
    /// Without the mapping the original call cannot be reconstructed, so we fail the request.
    /// </exception>
    private static ChatMessage ConvertMcpApprovalResponse(
        string approvalRequestId,
        bool approve,
        AgentSessionStateBag? stateBag,
        bool recordDecision)
    {
        var entry = recordDecision
            ? ToolApprovalIdMap.RecordDecision(stateBag, approvalRequestId, approve)
            : ToolApprovalIdMap.ResolveEntry(stateBag, approvalRequestId)
                ?? throw new InvalidOperationException(
                    $"No approval mapping recorded for wire id '{approvalRequestId}'.");

        return new ChatMessage(
            ChatRole.User,
            [new ToolApprovalResponseContent(entry.AfRequestId, approve, CreateApprovalToolCall(entry, entry.Arguments))]);
    }

    private static ToolCallContent CreateApprovalToolCall(
        ToolApprovalIdMap.ApprovalEntry entry,
        string? arguments)
    {
        var parsedArguments = ParseFunctionArgumentsObject(arguments);
        if (entry.IsMcpToolCall)
        {
            return new McpServerToolCallContent(
                entry.CallId,
                entry.McpToolName ?? entry.Name,
                entry.McpServerLabel)
            {
                Arguments = parsedArguments,
            };
        }

        return new FunctionCallContent(entry.CallId, entry.Name, parsedArguments);
    }

    private static void AppendMcpCallMessages(
        List<ChatMessage> messages,
        McpToolCallItem mcpCall,
        AgentSessionStateBag? stateBag)
    {
        var arguments = ParseFunctionArgumentsObject(mcpCall.ToolArguments?.ToString());
        bool hasTerminalResult = mcpCall.Status is McpToolCallStatus.Completed
            or McpToolCallStatus.Failed
            or McpToolCallStatus.Incomplete;
        string? failureMessage = GetMcpFailureMessage(mcpCall);
        string output = mcpCall.ToolOutput ?? string.Empty;

        if (LocalMcpCallIdMap.ResolveEntry(stateBag, mcpCall.Id) is { } localMcpEntry)
        {
            if (!string.Equals(localMcpEntry.ServerLabel, mcpCall.ServerLabel, StringComparison.Ordinal)
                || !string.Equals(localMcpEntry.ToolName, mcpCall.ToolName, StringComparison.Ordinal))
            {
                throw new InvalidOperationException(
                    $"Local MCP mapping for wire id '{mcpCall.Id}' does not match the replayed MCP call.");
            }

            messages.Add(new ChatMessage(
                ChatRole.Assistant,
                [new FunctionCallContent(localMcpEntry.CallId, localMcpEntry.FunctionName, arguments)]));
            if (hasTerminalResult)
            {
                var result = new FunctionResultContent(localMcpEntry.CallId, output);
                if (failureMessage is not null)
                {
                    result.Exception = new InvalidOperationException(failureMessage);
                }

                messages.Add(new ChatMessage(
                    ChatRole.Tool,
                    [result]));
            }

            return;
        }

        if (NativeMcpCallIdMap.ResolveEntry(stateBag, mcpCall.Id) is { } nativeMcpEntry)
        {
            if (!string.Equals(nativeMcpEntry.ServerLabel, mcpCall.ServerLabel, StringComparison.Ordinal)
                || !string.Equals(nativeMcpEntry.ToolName, mcpCall.ToolName, StringComparison.Ordinal))
            {
                throw new InvalidOperationException(
                    $"Native MCP mapping for wire id '{mcpCall.Id}' does not match the replayed MCP call.");
            }

            AppendNativeMcpMessages(
                messages,
                nativeMcpEntry.CallId,
                nativeMcpEntry.ToolName,
                nativeMcpEntry.ServerLabel,
                arguments,
                output,
                hasTerminalResult,
                failureMessage);
            return;
        }

        AppendNativeMcpMessages(
            messages,
            mcpCall.Id,
            mcpCall.ToolName,
            mcpCall.ServerLabel,
            arguments,
            output,
            hasTerminalResult,
            failureMessage);
    }

    private static void AppendNativeMcpMessages(
        List<ChatMessage> messages,
        string callId,
        string toolName,
        string serverLabel,
        IDictionary<string, object?>? arguments,
        string output,
        bool hasTerminalResult,
        string? failureMessage)
    {
        messages.Add(new ChatMessage(
            ChatRole.Assistant,
            [new McpServerToolCallContent(callId, toolName, serverLabel)
            {
                Arguments = arguments,
            }]));
        if (hasTerminalResult)
        {
            AIContent result = failureMessage is null
                ? new MeaiTextContent(output)
                : new ErrorContent(failureMessage);
            messages.Add(new ChatMessage(
                ChatRole.Tool,
                [new McpServerToolResultContent(callId)
                {
                    Outputs = [result],
                }]));
        }
    }

    private static string? GetMcpFailureMessage(McpToolCallItem mcpCall)
    {
        if (mcpCall.Status is not (McpToolCallStatus.Failed or McpToolCallStatus.Incomplete))
        {
            return null;
        }

        if (mcpCall.Error is { } errorData && !errorData.ToMemory().IsEmpty)
        {
            try
            {
                using JsonDocument document = JsonDocument.Parse(errorData);
                if (document.RootElement.ValueKind == JsonValueKind.Object
                    && document.RootElement.TryGetProperty("message", out JsonElement messageElement)
                    && messageElement.ValueKind == JsonValueKind.String
                    && messageElement.GetString() is { Length: > 0 } objectMessage)
                {
                    return objectMessage;
                }

                if (document.RootElement.ValueKind == JsonValueKind.String
                    && document.RootElement.GetString() is { Length: > 0 } stringMessage)
                {
                    return stringMessage;
                }
            }
            catch (JsonException)
            {
                // Fall through to the status-based message for malformed provider errors.
            }
        }

        return $"MCP tool call ended with status '{mcpCall.Status}'.";
    }

    [UnconditionalSuppressMessage("Trimming", "IL2026", Justification = "Deserializing tool-call arguments from SDK input.")]
    [UnconditionalSuppressMessage("AOT", "IL3050", Justification = "Deserializing tool-call arguments from SDK input.")]
    private static Dictionary<string, object?>? ParseFunctionArgumentsObject(string? arguments)
    {
        if (string.IsNullOrWhiteSpace(arguments))
        {
            return null;
        }

        try
        {
            return JsonSerializer.Deserialize<Dictionary<string, object?>>(arguments);
        }
        catch (JsonException)
        {
            return new Dictionary<string, object?> { ["_raw"] = arguments };
        }
    }

    private static ChatMessage? ConvertOutputItemToMessage(ResponseItem item, AgentSessionStateBag? stateBag)
    {
        return item switch
        {
            MessageResponseItem msg => ConvertMessageItem(msg),
            FunctionCallResponseItem funcCall => ConvertFunctionToolCall(funcCall),
            FunctionCallOutputResponseItem funcOutput => ConvertFunctionCallOutput(funcOutput),
            McpToolCallApprovalRequestItem approvalRequest => ConvertMcpApprovalRequest(
                approvalRequest.Id,
                approvalRequest.ServerLabel,
                approvalRequest.ToolName,
                approvalRequest.ToolArguments?.ToString(),
                stateBag),
            McpToolCallApprovalResponseItem approvalResponse => ConvertMcpApprovalResponse(
                approvalResponse.ApprovalRequestId,
                approvalResponse.Approved,
                stateBag,
                recordDecision: false),
            ComputerCallResponseItem computerCall => ComputerToolItemConverter.ToChatMessage(computerCall),
            ComputerCallOutputResponseItem computerCallOutput => ComputerToolItemConverter.ToChatMessage(computerCallOutput),
            ReasoningResponseItem => null,
            _ => null
        };
    }

    private static void AppendImageContent(List<AIContent> contents, string? imageUrl, string? fileId)
    {
        if (!string.IsNullOrEmpty(imageUrl))
        {
            if (imageUrl.StartsWith("data:", StringComparison.OrdinalIgnoreCase))
            {
                contents.Add(new DataContent(imageUrl, "image/*"));
            }
            else if (Uri.TryCreate(imageUrl, UriKind.Absolute, out Uri? parsedUri))
            {
                contents.Add(new UriContent(parsedUri, "image/*"));
            }
        }
        else if (!string.IsNullOrEmpty(fileId))
        {
            contents.Add(new HostedFileContent(fileId));
        }
    }

    private static void AppendFileContent(
        List<AIContent> contents,
        Uri? fileUrl,
        BinaryData? fileBytes,
        string? mediaType,
        string? fileId,
        string? filename)
    {
        if (fileUrl is not null)
        {
            var content = new UriContent(fileUrl, "application/octet-stream");
            if (!string.IsNullOrEmpty(filename))
            {
                content.AdditionalProperties = new AdditionalPropertiesDictionary { ["filename"] = filename };
            }

            contents.Add(content);
            return;
        }

        if (fileBytes is not null)
        {
            // If the inline file carries text/* content within the decode cap, decode it inline as
            // TextContent so {System.LastMessageText} (and other text-only consumers) sees the file's
            // body rather than an opaque blob.
            if (TryDecodeInlineTextFile(fileBytes, mediaType, filename, out var decodedText))
            {
                contents.Add(new MeaiTextContent(decodedText));
            }
            else
            {
                string effectiveMediaType = string.IsNullOrWhiteSpace(mediaType)
                    ? "application/octet-stream"
                    : mediaType;
                var dataContent = new DataContent(fileBytes.ToMemory(), effectiveMediaType);
                if (!string.IsNullOrEmpty(filename))
                {
                    dataContent.AdditionalProperties = new AdditionalPropertiesDictionary { ["filename"] = filename };
                }

                contents.Add(dataContent);
            }

            return;
        }

        if (!string.IsNullOrEmpty(fileId))
        {
            var hosted = new HostedFileContent(fileId);
            if (!string.IsNullOrEmpty(filename))
            {
                hosted.AdditionalProperties = new AdditionalPropertiesDictionary { ["filename"] = filename };
            }

            contents.Add(hosted);
            return;
        }

        if (!string.IsNullOrEmpty(filename))
        {
            contents.Add(new MeaiTextContent($"[File: {filename}]"));
        }
    }

    private static bool TryDecodeInlineTextFile(BinaryData fileBytes, string? mediaType, string? filename, out string text)
    {
        // Cap the decoded payload at 12 MiB (equivalent to the previous 16 MiB base64 cap) so an
        // oversized client-supplied attachment cannot trigger an unbounded UTF-8 string allocation.
        const int MaxDecodedBytes = 12 * 1024 * 1024;

        text = string.Empty;
        if (string.IsNullOrEmpty(mediaType)
            || !mediaType.StartsWith("text/", StringComparison.OrdinalIgnoreCase))
        {
            return false;
        }

        ReadOnlyMemory<byte> memory = fileBytes.ToMemory();
        if (memory.Length > MaxDecodedBytes)
        {
            return false;
        }

        try
        {
            string decoded = s_strictUtf8.GetString(memory.Span);
            text = string.IsNullOrEmpty(filename) ? decoded : $"[File: {filename}]\n{decoded}";
            return true;
        }
        catch (DecoderFallbackException)
        {
            return false;
        }
    }

    private static ChatRole ConvertMessageRole(MessageRole role)
    {
        return role switch
        {
            MessageRole.User => ChatRole.User,
            MessageRole.Assistant => ChatRole.Assistant,
            MessageRole.System => ChatRole.System,
            MessageRole.Developer => new ChatRole("developer"),
            _ => ChatRole.User
        };
    }
}
