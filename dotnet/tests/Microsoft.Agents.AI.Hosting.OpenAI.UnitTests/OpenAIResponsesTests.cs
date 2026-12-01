// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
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
                new FunctionCallContent(string.Empty, "empty_id_server_tool")
                {
                    InformationalOnly = true
                },
                new FunctionCallContent("call_client", "client_tool", new Dictionary<string, object?> { ["arg"] = 42 })
            ]),
            new ChatMessage(ChatRole.Tool,
            [
                new FunctionResultContent("call_server", "server_result"),
                new FunctionResultContent("call_orphan", "orphan_result"),
                new FunctionResultContent(string.Empty, "empty_id_orphan_result")
            ])
        ]);

        // Act
        JsonElement payload = OpenAIResponses.WriteResponse(response, "resp_mixed");

        // Assert
        List<JsonElement> output = payload.GetProperty("output").EnumerateArray().ToList();
        Assert.Equal(3, output.Count);

        Assert.Equal("function_call", output[0].GetProperty("type").GetString());
        Assert.Equal("call_client", output[0].GetProperty("call_id").GetString());
        Assert.Equal("client_tool", output[0].GetProperty("name").GetString());

        Assert.Equal("function_call_output", output[1].GetProperty("type").GetString());
        Assert.Equal("call_orphan", output[1].GetProperty("call_id").GetString());
        Assert.Equal("orphan_result", output[1].GetProperty("output").GetString());

        Assert.Equal("function_call_output", output[2].GetProperty("type").GetString());
        Assert.Equal(string.Empty, output[2].GetProperty("call_id").GetString());
        Assert.Equal("empty_id_orphan_result", output[2].GetProperty("output").GetString());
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
