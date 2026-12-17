// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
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

    [Fact]
    public void WriteResponse_InformationalOnlyFunctionCallAndPairedResult_AreOmitted()
    {
        // Arrange
        var response = new AgentResponse(
        [
            new ChatMessage(ChatRole.Assistant,
            [
                new FunctionCallContent("call_server", "get_weather", new Dictionary<string, object?> { ["location"] = "Valencia" })
                {
                    InformationalOnly = true
                }
            ]),
            new ChatMessage(ChatRole.Tool,
            [
                new FunctionResultContent("call_server", "Sunny in Valencia")
            ]),
            new ChatMessage(ChatRole.Assistant, "It is sunny in Valencia.")
        ]);

        // Act
        JsonElement payload = OpenAIResponses.WriteResponse(response, "resp_info_only");

        // Assert
        List<JsonElement> output = payload.GetProperty("output").EnumerateArray().ToList();
        JsonElement item = Assert.Single(output);
        Assert.Equal("message", item.GetProperty("type").GetString());
        Assert.Equal("It is sunny in Valencia.", item.GetProperty("content")[0].GetProperty("text").GetString());
    }

    [Fact]
    public void WriteResponse_MixedInformationalAndClientCalls_PreservesClientCallAndOrphanResult()
    {
        // Arrange
        var response = new AgentResponse(
        [
            new ChatMessage(ChatRole.Assistant,
            [
                new FunctionCallContent("call_server", "server_tool", new Dictionary<string, object?> { ["k"] = "v" })
                {
                    InformationalOnly = true
                },
                new FunctionCallContent("call_client", "client_tool", new Dictionary<string, object?> { ["arg"] = 42 })
            ]),
            new ChatMessage(ChatRole.Tool,
            [
                new FunctionResultContent("call_server", "server_result"),
                new FunctionResultContent("call_orphan", "orphan_result")
            ])
        ]);

        // Act
        JsonElement payload = OpenAIResponses.WriteResponse(response, "resp_mixed");

        // Assert
        List<JsonElement> output = payload.GetProperty("output").EnumerateArray().ToList();
        Assert.Equal(2, output.Count);

        Assert.Equal("function_call", output[0].GetProperty("type").GetString());
        Assert.Equal("call_client", output[0].GetProperty("call_id").GetString());
        Assert.Equal("client_tool", output[0].GetProperty("name").GetString());

        Assert.Equal("function_call_output", output[1].GetProperty("type").GetString());
        Assert.Equal("call_orphan", output[1].GetProperty("call_id").GetString());
        Assert.Equal("orphan_result", output[1].GetProperty("output").GetString());
    }

    [Fact]
    public void WriteResponse_EmptyCallIdInformationalPair_IsOmittedWhileUnpairedEmptyCallIdOrphanIsPreserved()
    {
        // Arrange
        var pairedResponse = new AgentResponse(
        [
            new ChatMessage(ChatRole.Assistant,
            [
                new FunctionCallContent(string.Empty, "empty_id_server_tool")
                {
                    InformationalOnly = true
                }
            ]),
            new ChatMessage(ChatRole.Tool,
            [
                new FunctionResultContent(string.Empty, "server_result")
                {
                    Exception = new InvalidOperationException("internal secret")
                }
            ]),
            new ChatMessage(ChatRole.Assistant, "Done.")
        ]);
        var orphanResponse = new AgentResponse(
        [
            new ChatMessage(ChatRole.Tool,
            [
                new FunctionResultContent(string.Empty, "empty_id_orphan_result")
            ])
        ]);

        // Act
        JsonElement pairedPayload = OpenAIResponses.WriteResponse(pairedResponse, "resp_empty_paired");
        JsonElement orphanPayload = OpenAIResponses.WriteResponse(orphanResponse, "resp_empty_orphan");

        // Assert
        List<JsonElement> pairedOutput = pairedPayload.GetProperty("output").EnumerateArray().ToList();
        JsonElement messageItem = Assert.Single(pairedOutput);
        Assert.Equal("message", messageItem.GetProperty("type").GetString());
        Assert.Equal("Done.", messageItem.GetProperty("content")[0].GetProperty("text").GetString());
        Assert.DoesNotContain("internal secret", pairedPayload.GetRawText(), StringComparison.Ordinal);

        List<JsonElement> orphanOutput = orphanPayload.GetProperty("output").EnumerateArray().ToList();
        JsonElement orphanItem = Assert.Single(orphanOutput);
        Assert.Equal("function_call_output", orphanItem.GetProperty("type").GetString());
        Assert.Equal(string.Empty, orphanItem.GetProperty("call_id").GetString());
        Assert.Equal("empty_id_orphan_result", orphanItem.GetProperty("output").GetString());
    }

    [Fact]
    public void WriteResponse_CrossMessageResultBeforeInformationalCall_IsOmitted()
    {
        // Arrange
        var response = new AgentResponse(
        [
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("call_server", "Sunny")]),
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call_server", "get_weather") { InformationalOnly = true }]),
            new ChatMessage(ChatRole.Assistant, "Done.")
        ]);

        // Act
        JsonElement payload = OpenAIResponses.WriteResponse(response, "resp_cross_msg_reversed");

        // Assert
        List<JsonElement> output = payload.GetProperty("output").EnumerateArray().ToList();
        JsonElement item = Assert.Single(output);
        Assert.Equal("message", item.GetProperty("type").GetString());
        Assert.Equal("Done.", item.GetProperty("content")[0].GetProperty("text").GetString());
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void WriteResponse_ReusedCallId_PreservesClientResultInBothOrders(bool serverFirst)
    {
        // Arrange
        ChatMessage[] serverMessages =
        [
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call_shared", "server_tool") { InformationalOnly = true }]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("call_shared", "server_result")])
        ];
        ChatMessage[] clientMessages =
        [
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call_shared", "client_tool")]),
            new ChatMessage(ChatRole.Tool, [new FunctionResultContent("call_shared", "client_result")])
        ];
        var response = new AgentResponse(serverFirst
            ? [.. serverMessages, .. clientMessages]
            : [.. clientMessages, .. serverMessages]);

        // Act
        JsonElement payload = OpenAIResponses.WriteResponse(response, "resp_reused_id");

        // Assert
        List<JsonElement> output = payload.GetProperty("output").EnumerateArray().ToList();
        Assert.Equal(2, output.Count);
        Assert.Equal("function_call", output[0].GetProperty("type").GetString());
        Assert.Equal("call_shared", output[0].GetProperty("call_id").GetString());
        Assert.Equal("client_tool", output[0].GetProperty("name").GetString());
        Assert.Equal("function_call_output", output[1].GetProperty("type").GetString());
        Assert.Equal("call_shared", output[1].GetProperty("call_id").GetString());
        Assert.Equal("client_result", output[1].GetProperty("output").GetString());
    }

    [Fact]
    public void WriteResponse_DuplicateResultsForSingleInformationalCall_AreAllOmitted()
    {
        // Arrange
        var response = new AgentResponse(
        [
            new ChatMessage(ChatRole.Assistant, [new FunctionCallContent("call_server", "server_tool") { InformationalOnly = true }]),
            new ChatMessage(ChatRole.Tool,
            [
                new FunctionResultContent("call_server", "dup_1"),
                new FunctionResultContent("call_server", "dup_2")
            ]),
            new ChatMessage(ChatRole.Assistant, "Done.")
        ]);

        // Act
        JsonElement payload = OpenAIResponses.WriteResponse(response, "resp_dup_results");

        // Assert
        List<JsonElement> output = payload.GetProperty("output").EnumerateArray().ToList();
        JsonElement item = Assert.Single(output);
        Assert.Equal("message", item.GetProperty("type").GetString());
        Assert.Equal("Done.", item.GetProperty("content")[0].GetProperty("text").GetString());
    }

    [Fact]
    public void WriteResponse_SameMessageReversedInformationalPair_IsOmitted()
    {
        // Arrange
        var response = new AgentResponse(
            new ChatMessage(ChatRole.Assistant,
            [
                new FunctionResultContent("call_server", "Sunny"),
                new FunctionCallContent("call_server", "get_weather") { InformationalOnly = true },
                new TextContent("Done.")
            ]));

        // Act
        JsonElement payload = OpenAIResponses.WriteResponse(response, "resp_same_msg");

        // Assert
        List<JsonElement> output = payload.GetProperty("output").EnumerateArray().ToList();
        JsonElement item = Assert.Single(output);
        Assert.Equal("message", item.GetProperty("type").GetString());
        Assert.Equal("Done.", item.GetProperty("content")[0].GetProperty("text").GetString());
    }

    [Fact]
    public async Task WriteResponseStreamAsync_InformationalOnlyFunctionCallAndPairedResult_AreOmittedWithContiguousOutputIndexAsync()
    {
        // Arrange
        static async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                [
                    new FunctionCallContent("call_server", "get_weather", new Dictionary<string, object?> { ["location"] = "Valencia" })
                    {
                        InformationalOnly = true
                    }
                ])
            {
                MessageId = "msg_1"
            };
            yield return new AgentResponseUpdate(
                ChatRole.Tool,
                [new FunctionResultContent("call_server", "Sunny in Valencia")])
            {
                MessageId = "msg_2"
            };
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                [new TextContent("It is sunny in Valencia.")])
            {
                MessageId = "msg_3"
            };
            await Task.CompletedTask;
        }

        // Act
        List<JsonElement> events = await CollectStreamEventsAsync(GetUpdatesAsync(), "resp_stream_info");

        // Assert
        Assert.DoesNotContain(events, e =>
            string.Equals(e.GetProperty("type").GetString(), "response.function_call_arguments.delta", StringComparison.Ordinal) ||
            string.Equals(e.GetProperty("type").GetString(), "response.function_call_arguments.done", StringComparison.Ordinal));

        List<JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        JsonElement addedEvent = Assert.Single(addedItems);
        Assert.Equal(0, addedEvent.GetProperty("output_index").GetInt32());
        Assert.Equal("message", addedEvent.GetProperty("item").GetProperty("type").GetString());

        JsonElement completed = events.Last(e => string.Equals(e.GetProperty("type").GetString(), "response.completed", StringComparison.Ordinal));
        List<JsonElement> finalOutput = completed.GetProperty("response").GetProperty("output").EnumerateArray().ToList();
        JsonElement finalItem = Assert.Single(finalOutput);
        Assert.Equal("message", finalItem.GetProperty("type").GetString());
        Assert.Equal("It is sunny in Valencia.", finalItem.GetProperty("content")[0].GetProperty("text").GetString());
    }

    [Fact]
    public async Task WriteResponseStreamAsync_MixedInformationalAndClientCalls_PreservesClientCallAndOrphanResultAsync()
    {
        // Arrange
        static async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                [
                    new FunctionCallContent("call_server", "server_tool") { InformationalOnly = true },
                    new FunctionCallContent("call_client", "client_tool", new Dictionary<string, object?> { ["x"] = 1 })
                ])
            {
                MessageId = "msg_1"
            };
            yield return new AgentResponseUpdate(
                ChatRole.Tool,
                [
                    new FunctionResultContent("call_server", "server_result"),
                    new FunctionResultContent("call_orphan", "orphan_result")
                ])
            {
                MessageId = "msg_2"
            };
            await Task.CompletedTask;
        }

        // Act
        List<JsonElement> events = await CollectStreamEventsAsync(GetUpdatesAsync(), "resp_stream_mixed");

        // Assert
        List<JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        Assert.Equal(2, addedItems.Count);
        Assert.Equal(0, addedItems[0].GetProperty("output_index").GetInt32());
        Assert.Equal("function_call", addedItems[0].GetProperty("item").GetProperty("type").GetString());
        Assert.Equal("call_client", addedItems[0].GetProperty("item").GetProperty("call_id").GetString());

        Assert.Equal(1, addedItems[1].GetProperty("output_index").GetInt32());
        Assert.Equal("function_call_output", addedItems[1].GetProperty("item").GetProperty("type").GetString());
        Assert.Equal("call_orphan", addedItems[1].GetProperty("item").GetProperty("call_id").GetString());

        JsonElement completed = events.Last(e => string.Equals(e.GetProperty("type").GetString(), "response.completed", StringComparison.Ordinal));
        List<JsonElement> finalOutput = completed.GetProperty("response").GetProperty("output").EnumerateArray().ToList();
        Assert.Equal(2, finalOutput.Count);
        Assert.Equal("call_client", finalOutput[0].GetProperty("call_id").GetString());
        Assert.Equal("call_orphan", finalOutput[1].GetProperty("call_id").GetString());
    }

    [Fact]
    public async Task WriteResponseStreamAsync_DeferredInformationalFlipMidStream_OmitsCallAndResultAndResumesLiveStreamingAsync()
    {
        // Arrange — mimics FunctionInvokingChatClient yielding a FunctionCallContent before executing it,
        // flipping InformationalOnly to true in place, then yielding its FunctionResultContent and final text.
        var timeline = new List<string>();
        var serverCall = new FunctionCallContent("call_server", "get_weather", new Dictionary<string, object?> { ["location"] = "Valencia" });

        async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
            timeline.Add("produce:prefix");
            yield return new AgentResponseUpdate(ChatRole.Assistant, [new TextContent("Checking...")]) { MessageId = "msg_1" };

            timeline.Add("produce:call");
            yield return new AgentResponseUpdate(ChatRole.Assistant, [serverCall]) { MessageId = "msg_1" };

            // Tool execution happens on the next MoveNextAsync() and flips InformationalOnly in place.
            serverCall.InformationalOnly = true;
            timeline.Add("produce:result");
            yield return new AgentResponseUpdate(ChatRole.Tool, [new FunctionResultContent("call_server", "Sunny")]) { MessageId = "msg_2" };

            timeline.Add("produce:answer");
            yield return new AgentResponseUpdate(ChatRole.Assistant, [new TextContent("Sunny!")]) { MessageId = "msg_3" };
            await Task.CompletedTask;
        }

        // Act
        List<JsonElement> events = [];
        await foreach (string frame in OpenAIResponses.WriteResponseStreamAsync(GetUpdatesAsync(), "resp_stream_flip"))
        {
            JsonElement evt = ParseSseFrame(frame);
            events.Add(evt);
            if (string.Equals(evt.GetProperty("type").GetString(), "response.output_text.delta", StringComparison.Ordinal))
            {
                timeline.Add($"consume:{evt.GetProperty("delta").GetString()}");
            }
        }

        // Assert — leading text streamed live before tool invocation and final text streamed after without leaking tool items.
        Assert.True(
            timeline.IndexOf("consume:Checking...") < timeline.IndexOf("produce:call"),
            $"Expected leading text to stream before tool call, timeline: {string.Join(", ", timeline)}");

        List<JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        Assert.Equal(2, addedItems.Count);
        Assert.Equal(0, addedItems[0].GetProperty("output_index").GetInt32());
        Assert.Equal("message", addedItems[0].GetProperty("item").GetProperty("type").GetString());
        Assert.Equal(1, addedItems[1].GetProperty("output_index").GetInt32());
        Assert.Equal("message", addedItems[1].GetProperty("item").GetProperty("type").GetString());

        JsonElement completed = events.Last(e => string.Equals(e.GetProperty("type").GetString(), "response.completed", StringComparison.Ordinal));
        List<JsonElement> finalOutput = completed.GetProperty("response").GetProperty("output").EnumerateArray().ToList();
        Assert.Equal(2, finalOutput.Count);
        Assert.Equal("Checking...", finalOutput[0].GetProperty("content")[0].GetProperty("text").GetString());
        Assert.Equal("Sunny!", finalOutput[1].GetProperty("content")[0].GetProperty("text").GetString());
    }

    [Fact]
    public async Task WriteResponseStreamAsync_MultipleClientFunctionCallsInSameMessage_UseDistinctOutputIndicesAsync()
    {
        // Arrange
        static async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                [
                    new FunctionCallContent("call_1", "tool_one"),
                    new FunctionCallContent("call_2", "tool_two")
                ])
            {
                MessageId = "msg_1"
            };
            await Task.CompletedTask;
        }

        // Act
        List<JsonElement> events = await CollectStreamEventsAsync(GetUpdatesAsync(), "resp_stream_multi_client");

        // Assert
        List<JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        Assert.Equal(2, addedItems.Count);
        Assert.Equal(0, addedItems[0].GetProperty("output_index").GetInt32());
        Assert.Equal("call_1", addedItems[0].GetProperty("item").GetProperty("call_id").GetString());
        Assert.Equal(1, addedItems[1].GetProperty("output_index").GetInt32());
        Assert.Equal("call_2", addedItems[1].GetProperty("item").GetProperty("call_id").GetString());
    }

    [Fact]
    public async Task WriteResponseStreamAsync_MultipleClientFunctionResultsInSameMessage_UseDistinctOutputIndicesAsync()
    {
        // Arrange
        static async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
            yield return new AgentResponseUpdate(
                ChatRole.Tool,
                [
                    new FunctionResultContent("call_1", "result_one"),
                    new FunctionResultContent("call_2", "result_two")
                ])
            {
                MessageId = "msg_1"
            };
            await Task.CompletedTask;
        }

        // Act
        List<JsonElement> events = await CollectStreamEventsAsync(GetUpdatesAsync(), "resp_stream_multi_results");

        // Assert
        List<JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        Assert.Equal(2, addedItems.Count);
        Assert.Equal(0, addedItems[0].GetProperty("output_index").GetInt32());
        Assert.Equal("call_1", addedItems[0].GetProperty("item").GetProperty("call_id").GetString());
        Assert.Equal(1, addedItems[1].GetProperty("output_index").GetInt32());
        Assert.Equal("call_2", addedItems[1].GetProperty("item").GetProperty("call_id").GetString());
    }

    [Fact]
    public async Task WriteResponseStreamAsync_CrossUpdateResultBeforeInformationalCall_OmitsBothWithContiguousOutputIndexAsync()
    {
        // Arrange
        static async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
            yield return new AgentResponseUpdate(
                ChatRole.Tool,
                [new FunctionResultContent("call_server", "secret_result")])
            {
                MessageId = "msg_1"
            };
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                [new FunctionCallContent("call_server", "get_weather") { InformationalOnly = true }])
            {
                MessageId = "msg_2"
            };
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                [new TextContent("Done.")])
            {
                MessageId = "msg_3"
            };
            await Task.CompletedTask;
        }

        // Act
        List<JsonElement> events = await CollectStreamEventsAsync(GetUpdatesAsync(), "resp_stream_reversed");

        // Assert
        List<JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        JsonElement addedItem = Assert.Single(addedItems);
        Assert.Equal(0, addedItem.GetProperty("output_index").GetInt32());
        Assert.Equal("message", addedItem.GetProperty("item").GetProperty("type").GetString());

        JsonElement completed = events.Last(e => string.Equals(e.GetProperty("type").GetString(), "response.completed", StringComparison.Ordinal));
        List<JsonElement> finalOutput = completed.GetProperty("response").GetProperty("output").EnumerateArray().ToList();
        JsonElement finalItem = Assert.Single(finalOutput);
        Assert.Equal("message", finalItem.GetProperty("type").GetString());
        Assert.Equal("Done.", finalItem.GetProperty("content")[0].GetProperty("text").GetString());
    }

    [Fact]
    public async Task WriteResponseStreamAsync_EmptyCallIdInformationalPair_IsOmittedAsync()
    {
        // Arrange
        var serverCall = new FunctionCallContent(string.Empty, "empty_id_server_tool");

        async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
            yield return new AgentResponseUpdate(ChatRole.Assistant, [serverCall]) { MessageId = "msg_1" };

            serverCall.InformationalOnly = true;
            yield return new AgentResponseUpdate(
                ChatRole.Tool,
                [
                    new FunctionResultContent(string.Empty, "server_result")
                    {
                        Exception = new InvalidOperationException("internal secret")
                    }
                ])
            {
                MessageId = "msg_2"
            };
            yield return new AgentResponseUpdate(ChatRole.Assistant, [new TextContent("Done.")]) { MessageId = "msg_3" };
            await Task.CompletedTask;
        }

        // Act
        List<JsonElement> events = await CollectStreamEventsAsync(GetUpdatesAsync(), "resp_stream_empty_id");

        // Assert
        Assert.DoesNotContain(events, e => e.GetRawText().Contains("internal secret", StringComparison.Ordinal));
        List<JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        JsonElement addedItem = Assert.Single(addedItems);
        Assert.Equal(0, addedItem.GetProperty("output_index").GetInt32());
        Assert.Equal("message", addedItem.GetProperty("item").GetProperty("type").GetString());
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task WriteResponseStreamAsync_ReusedCallId_PreservesClientResultInBothOrdersAsync(bool serverFirst)
    {
        // Arrange
        async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
            AgentResponseUpdate[] serverUpdates =
            [
                new AgentResponseUpdate(ChatRole.Assistant, [new FunctionCallContent("call_shared", "server_tool") { InformationalOnly = true }]) { MessageId = "msg_s1" },
                new AgentResponseUpdate(ChatRole.Tool, [new FunctionResultContent("call_shared", "server_result")]) { MessageId = "msg_s2" }
            ];
            AgentResponseUpdate[] clientUpdates =
            [
                new AgentResponseUpdate(ChatRole.Assistant, [new FunctionCallContent("call_shared", "client_tool")]) { MessageId = "msg_c1" },
                new AgentResponseUpdate(ChatRole.Tool, [new FunctionResultContent("call_shared", "client_result")]) { MessageId = "msg_c2" }
            ];

            AgentResponseUpdate[] orderedUpdates = serverFirst
                ? [.. serverUpdates, .. clientUpdates]
                : [.. clientUpdates, .. serverUpdates];
            foreach (AgentResponseUpdate update in orderedUpdates)
            {
                yield return update;
            }

            await Task.CompletedTask;
        }

        // Act
        List<JsonElement> events = await CollectStreamEventsAsync(GetUpdatesAsync(), "resp_stream_reused_id");

        // Assert
        List<JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        Assert.Equal(2, addedItems.Count);
        Assert.Equal(0, addedItems[0].GetProperty("output_index").GetInt32());
        Assert.Equal("function_call", addedItems[0].GetProperty("item").GetProperty("type").GetString());
        Assert.Equal("client_tool", addedItems[0].GetProperty("item").GetProperty("name").GetString());
        Assert.Equal(1, addedItems[1].GetProperty("output_index").GetInt32());
        Assert.Equal("function_call_output", addedItems[1].GetProperty("item").GetProperty("type").GetString());
        Assert.Equal("client_result", addedItems[1].GetProperty("item").GetProperty("output").GetString());
    }

    [Fact]
    public async Task WriteResponseStreamAsync_DuplicateResultsForSingleInformationalCall_AreAllOmittedAsync()
    {
        // Arrange
        static async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
            yield return new AgentResponseUpdate(ChatRole.Assistant, [new FunctionCallContent("call_server", "server_tool") { InformationalOnly = true }]) { MessageId = "msg_1" };
            yield return new AgentResponseUpdate(ChatRole.Tool, [new FunctionResultContent("call_server", "dup_1")]) { MessageId = "msg_2" };
            yield return new AgentResponseUpdate(ChatRole.Tool, [new FunctionResultContent("call_server", "dup_2")]) { MessageId = "msg_3" };
            yield return new AgentResponseUpdate(ChatRole.Assistant, [new TextContent("Done.")]) { MessageId = "msg_4" };
            await Task.CompletedTask;
        }

        // Act
        List<JsonElement> events = await CollectStreamEventsAsync(GetUpdatesAsync(), "resp_stream_dup_results");

        // Assert
        List<JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        JsonElement addedItem = Assert.Single(addedItems);
        Assert.Equal(0, addedItem.GetProperty("output_index").GetInt32());
        Assert.Equal("message", addedItem.GetProperty("item").GetProperty("type").GetString());
    }

    [Fact]
    public async Task WriteResponseStreamAsync_AlreadyInformationalApprovalRequestAndResult_AreOmittedAsync()
    {
        // Arrange
        static async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
#pragma warning disable MEAI001
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                [
                    new ToolApprovalRequestContent(
                        "req_server",
                        new FunctionCallContent("call_server", "server_tool") { InformationalOnly = true })
                ])
            {
                MessageId = "msg_1"
            };
#pragma warning restore MEAI001
            yield return new AgentResponseUpdate(ChatRole.Tool, [new FunctionResultContent("call_server", "server_result")]) { MessageId = "msg_2" };
            yield return new AgentResponseUpdate(ChatRole.Assistant, [new TextContent("Done.")]) { MessageId = "msg_3" };
            await Task.CompletedTask;
        }

        // Act
        List<JsonElement> events = await CollectStreamEventsAsync(GetUpdatesAsync(), "resp_stream_info_approval");

        // Assert
        Assert.DoesNotContain(events, e => string.Equals(e.GetProperty("type").GetString(), "response.function_approval.requested", StringComparison.Ordinal));
        List<JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        JsonElement addedItem = Assert.Single(addedItems);
        Assert.Equal(0, addedItem.GetProperty("output_index").GetInt32());
        Assert.Equal("message", addedItem.GetProperty("item").GetProperty("type").GetString());
    }

    [Fact]
    public async Task WriteResponseStreamAsync_CancelWhileDrainingBufferedUpdates_StopsBeforeRemainingItemsAndCompletedAsync()
    {
        // Arrange
        using var cts = new CancellationTokenSource();

        static async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
            yield return new AgentResponseUpdate(ChatRole.Assistant, [new FunctionCallContent("call_1", "tool_one")]) { MessageId = "msg_1" };
            yield return new AgentResponseUpdate(ChatRole.Assistant, [new FunctionCallContent("call_2", "tool_two")]) { MessageId = "msg_2" };
            yield return new AgentResponseUpdate(ChatRole.Assistant, [new TextContent("After")]) { MessageId = "msg_3" };
            await Task.CompletedTask;
        }

        List<JsonElement> emitted = [];

        // Act & Assert
        await Assert.ThrowsAsync<OperationCanceledException>(async () =>
        {
            await foreach (string frame in OpenAIResponses.WriteResponseStreamAsync(GetUpdatesAsync(), "resp_cancel_flush", cancellationToken: cts.Token))
            {
                JsonElement evt = ParseSseFrame(frame);
                emitted.Add(evt);
                if (string.Equals(evt.GetProperty("type").GetString(), "response.output_item.done", StringComparison.Ordinal))
                {
                    await cts.CancelAsync();
                }
            }
        });

        Assert.DoesNotContain(emitted, e => e.GetRawText().Contains("call_2", StringComparison.Ordinal));
        Assert.DoesNotContain(emitted, e => string.Equals(e.GetProperty("type").GetString(), "response.completed", StringComparison.Ordinal));
    }

    [Fact]
    public async Task WriteResponseStreamAsync_LocalApprovalFollowedByInformationalPairAndClientItems_HasContiguousOutputIndexAsync()
    {
        // Arrange
        static async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
#pragma warning disable MEAI001
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                [
                    new ToolApprovalRequestContent(
                        "req_pending",
                        new FunctionCallContent("call_pending", "approve_me"))
                ])
            {
                MessageId = "msg_1"
            };
#pragma warning restore MEAI001
            yield return new AgentResponseUpdate(ChatRole.Assistant, [new FunctionCallContent("call_server", "server_tool") { InformationalOnly = true }]) { MessageId = "msg_2" };
            yield return new AgentResponseUpdate(ChatRole.Tool, [new FunctionResultContent("call_server", "server_result")]) { MessageId = "msg_3" };
            yield return new AgentResponseUpdate(ChatRole.Assistant, [new FunctionCallContent("call_client", "client_tool")]) { MessageId = "msg_4" };
            yield return new AgentResponseUpdate(ChatRole.Tool, [new FunctionResultContent("call_orphan", "orphan_result")]) { MessageId = "msg_5" };
            await Task.CompletedTask;
        }

        // Act
        List<JsonElement> events = await CollectStreamEventsAsync(GetUpdatesAsync(), "resp_stream_approval_index");

        // Assert
        Assert.Contains(events, e =>
            string.Equals(e.GetProperty("type").GetString(), "response.function_approval.requested", StringComparison.Ordinal) &&
            string.Equals(e.GetProperty("request_id").GetString(), "req_pending", StringComparison.Ordinal));

        List<JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        Assert.Equal(2, addedItems.Count);
        Assert.Equal(0, addedItems[0].GetProperty("output_index").GetInt32());
        Assert.Equal("call_client", addedItems[0].GetProperty("item").GetProperty("call_id").GetString());
        Assert.Equal(1, addedItems[1].GetProperty("output_index").GetInt32());
        Assert.Equal("call_orphan", addedItems[1].GetProperty("item").GetProperty("call_id").GetString());

        JsonElement completed = events.Last(e => string.Equals(e.GetProperty("type").GetString(), "response.completed", StringComparison.Ordinal));
        List<JsonElement> finalOutput = completed.GetProperty("response").GetProperty("output").EnumerateArray().ToList();
        Assert.Equal(2, finalOutput.Count);
        Assert.Equal("call_client", finalOutput[0].GetProperty("call_id").GetString());
        Assert.Equal("call_orphan", finalOutput[1].GetProperty("call_id").GetString());
    }

    [Fact]
    public async Task WriteResponseStreamAsync_InterleavedMcpApprovalAndInformationalFunctionCalls_PreservesMcpAndContiguousOutputIndexAsync()
    {
        // Arrange
        static async IAsyncEnumerable<AgentResponseUpdate> GetUpdatesAsync()
        {
#pragma warning disable MEAI001
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                [
                    new ToolApprovalRequestContent(
                        "req_local",
                        new FunctionCallContent("call_local_approve", "approve_me")),
                    new McpServerToolCallContent("mcp_done", "docs_search", "microsoft_learn")
                    {
                        Arguments = new Dictionary<string, object?> { ["query"] = "Responses" }
                    },
                    new McpServerToolCallContent("mcp_pending", "lookup", "microsoft_learn")
                ])
            {
                MessageId = "msg_1"
            };
#pragma warning restore MEAI001
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                [new FunctionCallContent("call_server", "server_tool") { InformationalOnly = true }])
            {
                MessageId = "msg_2"
            };
            yield return new AgentResponseUpdate(
                ChatRole.Tool,
                [new FunctionResultContent("call_server", "server_result")])
            {
                MessageId = "msg_3"
            };
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                [new McpServerToolResultContent("mcp_done") { Outputs = [new TextContent("MCP docs result")] }])
            {
                MessageId = "msg_4"
            };
            yield return new AgentResponseUpdate(
                ChatRole.Assistant,
                [new FunctionCallContent("call_client", "client_tool")])
            {
                MessageId = "msg_5"
            };
            await Task.CompletedTask;
        }

        // Act
        List<JsonElement> events = await CollectStreamEventsAsync(GetUpdatesAsync(), "resp_stream_mcp_interleaved");

        // Assert
        Assert.Contains(events, e =>
            string.Equals(e.GetProperty("type").GetString(), "response.function_approval.requested", StringComparison.Ordinal) &&
            string.Equals(e.GetProperty("request_id").GetString(), "req_local", StringComparison.Ordinal));

        List<JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        Assert.Equal(3, addedItems.Count);
        Assert.Equal(0, addedItems[0].GetProperty("output_index").GetInt32());
        Assert.Equal("mcp_call", addedItems[0].GetProperty("item").GetProperty("type").GetString());
        Assert.Equal("mcp_done", addedItems[0].GetProperty("item").GetProperty("id").GetString());

        Assert.Equal(1, addedItems[1].GetProperty("output_index").GetInt32());
        Assert.Equal("function_call", addedItems[1].GetProperty("item").GetProperty("type").GetString());
        Assert.Equal("call_client", addedItems[1].GetProperty("item").GetProperty("call_id").GetString());

        Assert.Equal(2, addedItems[2].GetProperty("output_index").GetInt32());
        Assert.Equal("mcp_call", addedItems[2].GetProperty("item").GetProperty("type").GetString());
        Assert.Equal("mcp_pending", addedItems[2].GetProperty("item").GetProperty("id").GetString());

        JsonElement completed = events.Last(e => string.Equals(e.GetProperty("type").GetString(), "response.completed", StringComparison.Ordinal));
        List<JsonElement> finalOutput = completed.GetProperty("response").GetProperty("output").EnumerateArray().ToList();
        Assert.Equal(3, finalOutput.Count);
        Assert.Equal("mcp_done", finalOutput[0].GetProperty("id").GetString());
        Assert.Equal("call_client", finalOutput[1].GetProperty("call_id").GetString());
        Assert.Equal("mcp_pending", finalOutput[2].GetProperty("id").GetString());
    }

    private static async Task<List<JsonElement>> CollectStreamEventsAsync(
        IAsyncEnumerable<AgentResponseUpdate> updates,
        string responseId)
    {
        List<JsonElement> events = [];
        await foreach (string frame in OpenAIResponses.WriteResponseStreamAsync(updates, responseId))
        {
            events.Add(ParseSseFrame(frame));
        }

        return events;
    }

    private static JsonElement ParseSseFrame(string frame)
    {
        string dataLine = frame
            .Split('\n', StringSplitOptions.RemoveEmptyEntries)
            .Single(line => line.StartsWith("data: ", StringComparison.Ordinal));
        using JsonDocument doc = JsonDocument.Parse(dataLine["data: ".Length..]);
        return doc.RootElement.Clone();
    }
}
