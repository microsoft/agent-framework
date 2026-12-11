// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hosting.OpenAI.UnitTests;

/// <summary>
/// Unit tests for the <see cref="OpenAIResponses"/> helper facade.
/// </summary>
public class OpenAIResponsesTests
{
    [Fact]
    public void ToAgentRunRequest_StringInput_ProducesUserMessage()
    {
        // Arrange
        using var doc = JsonDocument.Parse("""{ "input": "Hello there" }""");

        // Act
        var request = OpenAIResponses.ToAgentRunRequest(doc.RootElement);

        // Assert
        var message = Assert.Single(request.Messages);
        Assert.Equal(ChatRole.User, message.Role);
        Assert.Equal("Hello there", message.Text);
        Assert.Null(request.Options);
    }

    [Fact]
    public void ToAgentRunRequest_DangerousClientFunctionOptInWithoutTools_ReturnsNullOptions()
    {
        // Arrange
        using var doc = JsonDocument.Parse("""{ "input": "Hello there" }""");
#pragma warning disable MAAI001
        var mapOptions = new OpenAIResponsesMapOptions
        {
            DangerouslyAllowClientFunctionTools = true
        };
#pragma warning restore MAAI001

        // Act
        var request = OpenAIResponses.ToAgentRunRequest(doc.RootElement, mapOptions);

        // Assert
        Assert.Null(request.Options);
    }

    [Fact]
    public void ToAgentRunRequest_DangerousClientFunctionOptIn_ReturnsRunOptions()
    {
        // Arrange
        using var doc = JsonDocument.Parse(
            """
            {
              "input": "Hello there",
              "tools": [
                {
                  "type": "function",
                  "name": "client_function",
                  "parameters": { "type": "object" }
                }
              ]
            }
            """);
#pragma warning disable MAAI001
        var mapOptions = new OpenAIResponsesMapOptions
        {
            DangerouslyAllowClientFunctionTools = true
        };
#pragma warning restore MAAI001

        // Act
        OpenAIResponsesRunRequest request =
            OpenAIResponses.ToAgentRunRequest(doc.RootElement, mapOptions);

        // Assert
        ChatClientAgentRunOptions runOptions =
            Assert.IsType<ChatClientAgentRunOptions>(request.Options);
        AIFunctionDeclaration function =
            Assert.IsAssignableFrom<AIFunctionDeclaration>(Assert.Single(runOptions.ChatOptions!.Tools!));
        Assert.Equal("client_function", function.Name);
    }

    [Fact]
    public void GetSessionStoreId_PreviousResponseId_IsReturned()
    {
        // Arrange
        using var doc = JsonDocument.Parse("""{ "input": "hi", "previous_response_id": "resp_abc" }""");
        var request = OpenAIResponses.ToAgentRunRequest(doc.RootElement);

        // Act & Assert
        Assert.Equal("resp_abc", OpenAIResponses.GetSessionStoreId(request));
    }

    [Fact]
    public void GetSessionStoreId_ConversationId_IsReturned()
    {
        // Arrange
        using var doc = JsonDocument.Parse("""{ "input": "hi", "conversation": "conv_xyz" }""");
        var request = OpenAIResponses.ToAgentRunRequest(doc.RootElement);

        // Act & Assert
        Assert.Equal("conv_xyz", OpenAIResponses.GetSessionStoreId(request));
    }

    [Fact]
    public void GetSessionStoreId_BothPresent_PrefersPreviousResponseId()
    {
        // Arrange
        using var doc = JsonDocument.Parse("""{ "input": "hi", "previous_response_id": "resp_abc", "conversation": "conv_xyz" }""");
        var request = OpenAIResponses.ToAgentRunRequest(doc.RootElement);

        // Act & Assert
        Assert.Equal("resp_abc", OpenAIResponses.GetSessionStoreId(request));
    }

    [Fact]
    public void GetSessionStoreId_NoContinuationKey_ReturnsNull()
    {
        // Arrange
        using var doc = JsonDocument.Parse("""{ "input": "hi" }""");
        var request = OpenAIResponses.ToAgentRunRequest(doc.RootElement);

        // Act & Assert
        Assert.Null(OpenAIResponses.GetSessionStoreId(request));
    }

    [Fact]
    public void ToAgentRunRequest_InvalidBody_ThrowsArgumentException()
    {
        // Arrange (missing the required "input" field)
        using var doc = JsonDocument.Parse("""{ "model": "x" }""");

        // Act & Assert
        Assert.Throws<ArgumentException>("body", () => OpenAIResponses.ToAgentRunRequest(doc.RootElement));
    }

    [Fact]
    public void ToAgentRunRequest_MalformedBody_ThrowsArgumentException()
    {
        // Arrange (an array is not a valid Responses body)
        using var doc = JsonDocument.Parse("""[ 1, 2, 3 ]""");

        // Act & Assert
        Assert.Throws<ArgumentException>("body", () => OpenAIResponses.ToAgentRunRequest(doc.RootElement));
    }

    [Fact]
    public void CreateResponseId_HasResponsePrefix()
    {
        // Act
        string id = OpenAIResponses.CreateResponseId();

        // Assert
        Assert.StartsWith("resp_", id);
    }

    [Fact]
    public void WriteResponse_RendersIdAndOutputText()
    {
        // Arrange
        var response = new AgentResponse(new ChatMessage(ChatRole.Assistant, "Hello from the agent"));
        const string ResponseId = "resp_test123";

        // Act
        JsonElement payload = OpenAIResponses.WriteResponse(response, ResponseId, conversationId: "conv_1");

        // Assert
        Assert.Equal(ResponseId, payload.GetProperty("id").GetString());
        Assert.Equal("conv_1", payload.GetProperty("conversation").GetProperty("id").GetString());
        Assert.Contains("Hello from the agent", payload.GetRawText());
    }

    [Fact]
    public void WriteResponse_WithMcpContent_RendersMcpApprovalAndCallItems()
    {
        // Arrange
        McpServerToolCallContent approvalCall = new("mcpr_1", "docs_search", "microsoft_learn")
        {
            Arguments = new Dictionary<string, object?> { ["query"] = "Stream" }
        };
        AgentResponse response = new(
        [
            new ChatMessage(ChatRole.Assistant,
            [
                new ToolApprovalRequestContent("mcpr_1", approvalCall),
                new ToolApprovalResponseContent("mcpr_1", approved: true, approvalCall) { Reason = "Allowed" },
                new McpServerToolCallContent("mcp_same_msg", "docs_search", "microsoft_learn")
                {
                    Arguments = new Dictionary<string, object?> { ["query"] = "Stream" }
                },
                new McpServerToolResultContent("mcp_same_msg") { Outputs = [new TextContent("Same msg result")] },
                new McpServerToolCallContent("mcp_cross_msg", "lookup", "microsoft_learn"),
                new McpServerToolCallContent("mcp_uncompleted", "pending", "microsoft_learn")
            ]),
            new ChatMessage(ChatRole.Assistant,
            [
                new McpServerToolResultContent("mcp_cross_msg") { Outputs = [new TextContent("Cross msg result")] }
            ])
        ]);

        // Act
        JsonElement payload = OpenAIResponses.WriteResponse(response, "resp_mcp_1");
        List<JsonElement> outputItems = payload.GetProperty("output").EnumerateArray().ToList();

        // Assert
        Assert.Equal(5, outputItems.Count);
        Assert.Equal("mcp_approval_request", outputItems[0].GetProperty("type").GetString());
        Assert.Equal("mcpr_1", outputItems[0].GetProperty("id").GetString());
        Assert.Equal("microsoft_learn", outputItems[0].GetProperty("server_label").GetString());

        Assert.Equal("mcp_approval_response", outputItems[1].GetProperty("type").GetString());
        Assert.Equal("mcpr_1", outputItems[1].GetProperty("approval_request_id").GetString());
        Assert.True(outputItems[1].GetProperty("approve").GetBoolean());
        Assert.Equal("Allowed", outputItems[1].GetProperty("reason").GetString());

        Assert.Equal("mcp_call", outputItems[2].GetProperty("type").GetString());
        Assert.Equal("mcp_same_msg", outputItems[2].GetProperty("id").GetString());
        Assert.Equal("Same msg result", outputItems[2].GetProperty("output").GetString());

        Assert.Equal("mcp_call", outputItems[3].GetProperty("type").GetString());
        Assert.Equal("mcp_cross_msg", outputItems[3].GetProperty("id").GetString());
        Assert.Equal("Cross msg result", outputItems[3].GetProperty("output").GetString());

        Assert.Equal("mcp_call", outputItems[4].GetProperty("type").GetString());
        Assert.Equal("mcp_uncompleted", outputItems[4].GetProperty("id").GetString());
        Assert.False(outputItems[4].TryGetProperty("output", out _));
    }

    [Fact]
    public void ToAgentRunRequest_WithMcpAndLocalApprovalResponses_ReconstructsMatchingToolCalls()
    {
        // Arrange
        using var doc = JsonDocument.Parse(
            """
            {
              "input": [{
                "type": "message",
                "role": "user",
                "content": [
                  {
                    "type": "function_approval_response",
                    "request_id": "mcpr_1",
                    "approved": true,
                    "function_call": {
                      "id": "mcpr_1",
                      "name": "docs_search",
                      "server_label": "microsoft_learn",
                      "arguments": { "query": "Stream" }
                    }
                  },
                  {
                    "type": "function_approval_response",
                    "request_id": "req_local_1",
                    "approved": false,
                    "function_call": {
                      "id": "call_local_1",
                      "name": "get_weather",
                      "arguments": { "city": "Seattle" }
                    }
                  }
                ]
              }]
            }
            """);

        // Act
        OpenAIResponsesRunRequest request = OpenAIResponses.ToAgentRunRequest(doc.RootElement);

        // Assert
        ChatMessage message = Assert.Single(request.Messages);
        List<ToolApprovalResponseContent> responses = message.Contents.OfType<ToolApprovalResponseContent>().ToList();
        Assert.Equal(2, responses.Count);

        McpServerToolCallContent mcpCall = Assert.IsType<McpServerToolCallContent>(responses[0].ToolCall);
        Assert.Equal("mcpr_1", responses[0].RequestId);
        Assert.True(responses[0].Approved);
        Assert.Equal("docs_search", mcpCall.Name);
        Assert.Equal("microsoft_learn", mcpCall.ServerName);
        Assert.Equal("Stream", mcpCall.Arguments?["query"]?.ToString());

        FunctionCallContent localCall = Assert.IsType<FunctionCallContent>(responses[1].ToolCall);
        // Assert
        Assert.Equal("req_local_1", responses[1].RequestId);
        Assert.False(responses[1].Approved);
        Assert.Equal("get_weather", localCall.Name);
        Assert.Equal("Seattle", localCall.Arguments?["city"]?.ToString());
    }

    [Theory]
    [InlineData("", "docs_search")]
    [InlineData("mcpr_1", "")]
    public void ToAgentRunRequest_WithEmptyMcpApprovalCallIdentity_ThrowsArgumentException(string callId, string toolName)
    {
        // Arrange
        using var doc = JsonDocument.Parse(
            $$"""
            {
              "input": [{
                "type": "message",
                "role": "user",
                "content": [{
                  "type": "function_approval_response",
                  "request_id": "mcpr_1",
                  "approved": true,
                  "function_call": {
                    "id": "{{callId}}",
                    "name": "{{toolName}}",
                    "server_label": "microsoft_learn",
                    "arguments": {}
                  }
                }]
              }]
            }
            """);

        // Act & Assert
        Assert.Throws<ArgumentException>("body", () => OpenAIResponses.ToAgentRunRequest(doc.RootElement));
    }
}
