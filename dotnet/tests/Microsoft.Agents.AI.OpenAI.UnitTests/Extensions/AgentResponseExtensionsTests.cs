// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Text.Json;
using Microsoft.Extensions.AI;
using OpenAI.Chat;
using OpenAI.Responses;
using ChatMessage = Microsoft.Extensions.AI.ChatMessage;
using ChatRole = Microsoft.Extensions.AI.ChatRole;
using TextContent = Microsoft.Extensions.AI.TextContent;

namespace Microsoft.Agents.AI.OpenAI.UnitTests.Extensions;

/// <summary>
/// Unit tests for the AgentResponseExtensions class that provides OpenAI extension methods.
/// </summary>
public sealed class AgentResponseExtensionsTests
{
    /// <summary>
    /// Verify that AsOpenAIChatCompletion throws ArgumentNullException when response is null.
    /// </summary>
    [Fact]
    public void AsOpenAIChatCompletion_WithNullResponse_ThrowsArgumentNullException()
    {
        // Arrange
        AgentResponse? response = null;

        // Act & Assert
        var exception = Assert.Throws<ArgumentNullException>(
            () => response!.AsOpenAIChatCompletion());

        Assert.Equal("response", exception.ParamName);
    }

    /// <summary>
    /// Verify that AsOpenAIChatCompletion returns the RawRepresentation when it is a ChatCompletion.
    /// </summary>
    [Fact]
    public void AsOpenAIChatCompletion_WithChatCompletionRawRepresentation_ReturnsChatCompletion()
    {
        // Arrange
        ChatCompletion chatCompletion = ModelReaderWriterHelper.CreateChatCompletion("assistant_id", "Hello");
        var responseMessage = new ChatMessage(ChatRole.Assistant, [new TextContent("Hello")]);
        var agentResponse = new AgentResponse([responseMessage])
        {
            RawRepresentation = chatCompletion
        };

        // Act
        ChatCompletion result = agentResponse.AsOpenAIChatCompletion();

        // Assert
        Assert.NotNull(result);
        Assert.Same(chatCompletion, result);
    }

    /// <summary>
    /// Verify that AsOpenAIChatCompletion converts a ChatResponse when RawRepresentation is not a ChatCompletion.
    /// </summary>
    [Fact]
    public void AsOpenAIChatCompletion_WithNonChatCompletionRawRepresentation_ConvertsChatResponse()
    {
        // Arrange
        const string ResponseText = "This is a test response.";
        var responseMessage = new ChatMessage(ChatRole.Assistant, [new TextContent(ResponseText)]);
        var agentResponse = new AgentResponse([responseMessage])
        {
            RawRepresentation = new object(),
            ResponseId = "chatcmpl_fallback",
            CreatedAt = DateTimeOffset.FromUnixTimeSeconds(1700000000),
            FinishReason = Microsoft.Extensions.AI.ChatFinishReason.Length,
            Usage = new UsageDetails { InputTokenCount = 7, OutputTokenCount = 3, TotalTokenCount = 10 }
        };

        // Act
        ChatCompletion result = agentResponse.AsOpenAIChatCompletion();

        // Assert
        Assert.Equal("chatcmpl_fallback", result.Id);
        Assert.Equal(agentResponse.CreatedAt, result.CreatedAt);
        Assert.Equal(global::OpenAI.Chat.ChatFinishReason.Length, result.FinishReason);
        Assert.Equal(ResponseText, Assert.Single(result.Content).Text);
        Assert.Equal(7, result.Usage.InputTokenCount);
        Assert.Equal(3, result.Usage.OutputTokenCount);
        Assert.Equal(10, result.Usage.TotalTokenCount);
    }

    /// <summary>
    /// Verify that AsOpenAIResponse throws ArgumentNullException when response is null.
    /// </summary>
    [Fact]
    public void AsOpenAIResponse_WithNullResponse_ThrowsArgumentNullException()
    {
        // Arrange
        AgentResponse? response = null;

        // Act & Assert
        var exception = Assert.Throws<ArgumentNullException>(
            () => response!.AsOpenAIResponse());

        Assert.Equal("response", exception.ParamName);
    }

    /// <summary>
    /// Verify that AsOpenAIResponse converts a ChatResponse when RawRepresentation is not a ResponseResult.
    /// </summary>
    [Fact]
    public void AsOpenAIResponse_WithNonResponseResultRawRepresentation_ConvertsChatResponse()
    {
        // Arrange
        const string ResponseText = "This is a test response.";
        var responseMessage = new ChatMessage(ChatRole.Assistant, [new TextContent(ResponseText)]);
        var agentResponse = new AgentResponse([responseMessage])
        {
            RawRepresentation = ModelReaderWriterHelper.CreateChatCompletion("chatcmpl_unrelated", "Unrelated text"),
            ResponseId = "resp_fallback"
        };

        // Act
        var result = agentResponse.AsOpenAIResponse();

        // Assert
        using var wire = JsonDocument.Parse(ModelReaderWriter.Write(result).ToMemory());
        Assert.Equal("resp_fallback", wire.RootElement.GetProperty("id").GetString());
        var message = Assert.Single(wire.RootElement.GetProperty("output").EnumerateArray());
        Assert.Equal("assistant", message.GetProperty("role").GetString());
        var content = Assert.Single(message.GetProperty("content").EnumerateArray());
        Assert.Equal(ResponseText, content.GetProperty("text").GetString());
    }

    /// <summary>
    /// Verify that the native Responses model is preferred to an agent projection.
    /// </summary>
    [Fact]
    public void AsOpenAIResponse_WithResponseResultRawRepresentation_ReturnsOriginalInstance()
    {
        // Arrange
        const string Json = """
            {"id":"resp_native","object":"response","created_at":1700000000,"model":"test-model",
             "status":"completed","output":[{"type":"message","id":"msg_native","role":"assistant",
             "status":"completed","content":[{"type":"output_text","text":"Native text","annotations":[]}]}]}
            """;
        var native = ModelReaderWriter.Read<ResponseResult>(BinaryData.FromString(Json));
        Assert.NotNull(native);
        var response = new AgentResponse(new ChatMessage(ChatRole.Assistant, "Projected text"))
        {
            RawRepresentation = native
        };

        // Act
        var converted = response.AsOpenAIResponse();

        // Assert
        Assert.Same(native, converted);
    }
}

/// <summary>
/// Helper class for creating OpenAI model objects using ModelReaderWriter.
/// </summary>
internal static class ModelReaderWriterHelper
{
    public static ChatCompletion CreateChatCompletion(string id, string contentText)
    {
        string json = $$"""
        {
            "id": "{{id}}",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "gpt-4",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "{{contentText}}"
                    },
                    "finish_reason": "stop"
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 10,
                "total_tokens": 20
            }
        }
        """;

        return ModelReaderWriter.Read<ChatCompletion>(BinaryData.FromString(json))!;
    }
}
