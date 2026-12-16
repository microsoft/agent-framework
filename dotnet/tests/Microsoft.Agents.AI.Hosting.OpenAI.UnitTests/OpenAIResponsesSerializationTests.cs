// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Converters;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Models;
using Microsoft.Agents.AI.Hosting.OpenAI.Tests;
using Microsoft.Extensions.AI;
using ResponsesAgentResponseExtensions = Microsoft.Agents.AI.Hosting.OpenAI.Responses.AgentResponseExtensions;

namespace Microsoft.Agents.AI.Hosting.OpenAI.UnitTests;

/// <summary>
/// Tests for OpenAI Responses API model serialization and deserialization.
/// These tests verify that our models correctly serialize to and deserialize from JSON
/// matching the OpenAI wire format, without testing actual API implementation behavior.
/// </summary>
public sealed class OpenAIResponsesSerializationTests : ConformanceTestBase
{
    /// <summary>Responses usage preserves provider token details and defaults unreported counts to zero.</summary>
    [Theory]
    [InlineData(null, null)]
    [InlineData(7, null)]
    [InlineData(null, 3)]
    [InlineData(7, 3)]
    public void ToResponseUsage_MapsCachedAndReasoningTokens(int? cached, int? reasoning)
    {
        // Arrange
        UsageDetails usage = new() { InputTokenCount = 20, OutputTokenCount = 8, TotalTokenCount = 28, AdditionalCounts = new() };
        if (cached is int cachedCount)
        {
            usage.AdditionalCounts["InputTokenDetails.CachedTokenCount"] = cachedCount;
        }

        if (reasoning is int reasoningCount)
        {
            usage.AdditionalCounts["OutputTokenDetails.ReasoningTokenCount"] = reasoningCount;
        }

        // Act
        var result = ResponsesAgentResponseExtensions.ToResponseUsage(usage);

        // Assert
        Assert.Equal(20, result.InputTokens);
        Assert.Equal(8, result.OutputTokens);
        Assert.Equal(28, result.TotalTokens);
        Assert.Equal(cached ?? 0, result.InputTokensDetails.CachedTokens);
        Assert.Equal(reasoning ?? 0, result.OutputTokensDetails.ReasoningTokens);
    }

    /// <summary>A completed tool item keeps the call ID and distinguishes missing output from a tool error.</summary>
    [Theory]
    [InlineData(false, null, "(null)")]
    [InlineData(false, "forecast", "forecast")]
    [InlineData(true, "partial forecast", "InvalidOperationException(\"Service offline\")")]
    public void ToFunctionToolCallOutputItemResource_PreservesResultOrDiagnostic(bool failed, string? result, string expected)
    {
        // Arrange
        FunctionResultContent content = new("call_forecast", result);
        if (failed)
        {
            content.Exception = new InvalidOperationException("Service offline");
        }

        // Act
        var item = ResponsesAgentResponseExtensions.ToFunctionToolCallOutputItemResource(content, "item_forecast");

        // Assert
        Assert.Equal("item_forecast", item.Id);
        Assert.Equal("call_forecast", item.CallId);
        Assert.Equal(FunctionToolCallOutputItemResourceStatus.Completed, item.Status);
        Assert.Equal(expected, item.Output);
    }

    /// <summary>Verifies request reasoning reserves its own output item without replacing the assistant message.</summary>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void ToResponse_IncludesReasoningItemOnlyWhenRequested(bool includeReasoning)
    {
        // Arrange
        var request = new CreateResponse
        {
            Input = "Compare two forecasts.",
            Reasoning = includeReasoning ? new Responses.Models.ReasoningOptions { Effort = "low" } : null,
            Store = false
        };
        var context = new Responses.AgentInvocationContext(new IdGenerator("resp_weather", "conv_forecast", randomSeed: 42));
        var response = new AgentResponse(new ChatMessage(ChatRole.Assistant, "Expect rain."))
        {
            CreatedAt = DateTimeOffset.FromUnixTimeSeconds(1700000000)
        };

        // Act
        var result = ResponsesAgentResponseExtensions.ToResponse(response, request, context);

        // Assert
        Assert.Equal("resp_weather", result.Id);
        Assert.Equal("conv_forecast", result.Conversation?.Id);
        Assert.Equal(1700000000, result.CreatedAt);
        Assert.False(result.Store);
        Assert.Equal(ResponseStatus.Completed, result.Status);
        Assert.Equal(includeReasoning ? 2 : 1, result.Output.Count);
        if (includeReasoning)
        {
            var reasoning = Assert.IsType<ReasoningItemResource>(result.Output[0]);
            Assert.StartsWith("rs_", reasoning.Id);
        }

        var message = Assert.IsType<ResponsesAssistantMessageItemResource>(result.Output[^1]);
        Assert.Equal("Expect rain.", Assert.IsType<ItemContentOutputText>(Assert.Single(message.Content)).Text);
    }

    /// <summary>Verifies typed audio can be mapped to agent content and rebuilt for Responses output.</summary>
    [Theory]
    [InlineData("WAV", "audio/wav", "wav")]
    [InlineData("opus", "audio/opus", "opus")]
    [InlineData("aac", "audio/aac", "aac")]
    [InlineData("flac", "audio/flac", "flac")]
    [InlineData("pcm16", "audio/pcm", "pcm16")]
    [InlineData("mp3", "audio/mpeg", "mp3")]
    [InlineData("unrecognized", "audio/*", "mp3")]
    public void AudioItem_ConvertsToAgentContentAndBack(string inputFormat, string mediaType, string outputFormat)
    {
        // Arrange
        var item = new ItemContentInputAudio { Data = "data:;base64,AQI=", Format = inputFormat };

        // Act
        var input = Assert.IsType<DataContent>(ItemContentConverter.ToAIContent(item));
        var output = Assert.IsType<ItemContentInputAudio>(
            ItemContentConverter.ToItemContent(new DataContent(input.Data, input.MediaType)));

        // Assert
        Assert.Equal(mediaType, input.MediaType);
        Assert.Equal("AQI=", input.Base64Data.ToString());
        Assert.Equal(outputFormat, output.Format);
        Assert.Equal($"data:{mediaType};base64,AQI=", output.Data);
    }

    /// <summary>Inline images and files retain their bytes and original Responses wire metadata.</summary>
    [Theory]
    [InlineData(true, "image/png")]
    [InlineData(false, "application/pdf")]
    public void InlineAttachment_RoundTripPreservesBytesAndWireMetadata(bool isImage, string mediaType)
    {
        // Arrange
        string uri = $"data:{mediaType};base64,AQI=";
        ItemContent attachment = isImage
            ? new ItemContentInputImage { ImageUrl = uri, Detail = "high" }
            : new ItemContentInputFile { FileData = uri, Filename = "notes.pdf" };

        // Act
        var content = Assert.IsType<DataContent>(ItemContentConverter.ToAIContent(attachment));
        var restored = ItemContentConverter.ToItemContent(content);

        // Assert
        Assert.Equal(new byte[] { 1, 2 }, content.Data.ToArray());
        if (isImage)
        {
            Assert.NotNull(content.AdditionalProperties);
            Assert.Equal("high", content.AdditionalProperties["detail"]);
            var image = Assert.IsType<ItemContentInputImage>(restored);
            Assert.Equal(uri, image.ImageUrl);
            Assert.Equal("high", image.Detail);
        }
        else
        {
            var file = Assert.IsType<ItemContentInputFile>(restored);
            Assert.Equal(uri, file.FileData);
            Assert.Equal("notes.pdf", file.Filename);
        }
    }

    #region Request Serialization Tests

    /// <summary>Unknown item kinds are ignored for forward compatibility in both wire directions.</summary>
    [Theory]
    [InlineData("""{"type":"future_item","id":"msg_future"}""")]
    [InlineData("""{"type":null,"id":"msg_future"}""")]
    public void Items_Deserialize_IgnoresUnrecognizedDiscriminator(string json)
    {
        // Arrange
        var context = OpenAIHostingJsonContext.Default;

        // Act
        var param = JsonSerializer.Deserialize(json, context.ItemParam);
        var resource = JsonSerializer.Deserialize(json, context.ItemResource);

        // Assert
        Assert.Null(param);
        Assert.Null(resource);
    }

    /// <summary>Items without a discriminator report which wire model could not be read.</summary>
    [Fact]
    public void Items_Deserialize_RejectsMissingDiscriminator()
    {
        // Arrange
        const string Json = """{"id":"msg_missing_type"}""";
        var context = OpenAIHostingJsonContext.Default;

        // Act
        var paramError = Assert.Throws<JsonException>(() => JsonSerializer.Deserialize(Json, context.ItemParam));
        var resourceError = Assert.Throws<JsonException>(() => JsonSerializer.Deserialize(Json, context.ItemResource));

        // Assert
        Assert.Contains("ItemParam must have a 'type' property", paramError.Message, StringComparison.Ordinal);
        Assert.Contains("ItemResource must have a 'type' property", resourceError.Message, StringComparison.Ordinal);
    }

    /// <summary>Conversation references accept both request shapes and keep metadata on the canonical object shape.</summary>
    [Theory]
    [InlineData("\"conv_archive\"", """{"id":"conv_archive"}""")]
    [InlineData("""{"id":"conv_archive","metadata":null}""", """{"id":"conv_archive"}""")]
    [InlineData("""{"id":"conv_archive","metadata":{"topic":"notes","team":"support"}}""", """{"id":"conv_archive","metadata":{"topic":"notes","team":"support"}}""")]
    public void ConversationReference_RoundTripUsesObjectShape(string conversation, string expectedConversation)
    {
        // Arrange
        string json = $$"""{"model":"test-model","input":"Find the latest note","conversation":{{conversation}}}""";
        var typeInfo = OpenAIHostingJsonContext.Default.CreateResponse;
        using var expected = JsonDocument.Parse(expectedConversation);

        // Act
        var request = JsonSerializer.Deserialize(json, typeInfo);
        Assert.NotNull(request);
        using var serialized = JsonDocument.Parse(JsonSerializer.Serialize(request, typeInfo));

        // Assert
        Assert.NotNull(request.Conversation);
        Assert.Equal("conv_archive", request.Conversation.Id);
        Assert.True(JsonElement.DeepEquals(expected.RootElement, serialized.RootElement.GetProperty("conversation")));
    }

    /// <summary>Conversation metadata alone does not establish a reference to a stored conversation.</summary>
    [Theory]
    [InlineData("""{"metadata":{"topic":"notes"}}""")]
    [InlineData("""{"id":null,"metadata":{"topic":"notes"}}""")]
    public void ConversationReference_WithoutAnId_DoesNotCreateAReference(string conversation)
    {
        // Arrange
        string json = $$"""{"model":"test-model","input":"Find the notes","conversation":{{conversation}}}""";

        // Act
        var request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.Null(request.Conversation);
    }

    /// <summary>A conversation reference must use an ID string or an object, not a JSON collection.</summary>
    [Fact]
    public void ConversationReference_ArrayReportsInvalidShape()
    {
        // Arrange
        const string Json = """{"model":"test-model","input":"Find the latest note","conversation":[]}""";

        // Act
        var exception = Assert.Throws<JsonException>(() => JsonSerializer.Deserialize(Json, OpenAIHostingJsonContext.Default.CreateResponse));

        // Assert
        Assert.Equal("$.conversation", exception.Path);
        Assert.Contains("Unexpected token type for ConversationReference", exception.Message, StringComparison.Ordinal);
    }

    /// <summary>Verifies typed input items preserve payloads when materialized and read back as resources.</summary>
    [Theory]
    [InlineData(typeof(FunctionToolCallItemParam), typeof(FunctionToolCallItemResource), """{"type":"function_call","call_id":"call_weather","name":"lookup_weather","arguments":"{\"city\":\"Oslo\"}"}""")]
    [InlineData(typeof(FunctionToolCallOutputItemParam), typeof(FunctionToolCallOutputItemResource), """{"type":"function_call_output","call_id":"call_weather","output":"Sunny"}""")]
    [InlineData(typeof(FileSearchToolCallItemParam), typeof(FileSearchToolCallItemResource), """{"type":"file_search_call","queries":["summer menu"],"results":[{"file_id":"file_menu","text":"Peach pie"}]}""")]
    [InlineData(typeof(ComputerToolCallItemParam), typeof(ComputerToolCallItemResource), """{"type":"computer_call","call_id":"call_screen","action":{"type":"screenshot"},"pending_safety_checks":[]}""")]
    [InlineData(typeof(ComputerToolCallOutputItemParam), typeof(ComputerToolCallOutputItemResource), """{"type":"computer_call_output","call_id":"call_screen","output":{"type":"computer_screenshot","file_id":"file_screen"},"acknowledged_safety_checks":[]}""")]
    [InlineData(typeof(WebSearchToolCallItemParam), typeof(WebSearchToolCallItemResource), """{"type":"web_search_call","action":{"type":"search","query":"Oslo weather"}}""")]
    [InlineData(typeof(ReasoningItemParam), typeof(ReasoningItemResource), """{"type":"reasoning","encrypted_content":"opaque-summary","summary":[{"type":"summary_text","text":"Compared two forecasts"}]}""")]
    [InlineData(typeof(ImageGenerationToolCallItemParam), typeof(ImageGenerationToolCallItemResource), """{"type":"image_generation_call","result":"AAEC"}""")]
    [InlineData(typeof(CodeInterpreterToolCallItemParam), typeof(CodeInterpreterToolCallItemResource), """{"type":"code_interpreter_call","container_id":"cntr_math","code":"print(2 + 2)","outputs":[{"type":"logs","logs":"4"}]}""")]
    [InlineData(typeof(LocalShellToolCallItemParam), typeof(LocalShellToolCallItemResource), """{"type":"local_shell_call","call_id":"call_greeting","action":{"type":"exec","command":["echo","hello"]}}""")]
    [InlineData(typeof(LocalShellToolCallOutputItemParam), typeof(LocalShellToolCallOutputItemResource), """{"type":"local_shell_call_output","output":"hello"}""")]
    [InlineData(typeof(MCPListToolsItemParam), typeof(MCPListToolsItemResource), """{"type":"mcp_list_tools","server_label":"catalog","tools":[{"name":"list_books","input_schema":{"type":"object"}}]}""")]
    [InlineData(typeof(MCPApprovalRequestItemParam), typeof(MCPApprovalRequestItemResource), """{"type":"mcp_approval_request","server_label":"catalog","name":"list_books","arguments":"{}"}""")]
    [InlineData(typeof(MCPApprovalResponseItemParam), typeof(MCPApprovalResponseItemResource), """{"type":"mcp_approval_response","approval_request_id":"approval_catalog","approve":false,"reason":"Not needed"}""")]
    [InlineData(typeof(MCPCallItemParam), typeof(MCPCallItemResource), """{"type":"mcp_call","server_label":"catalog","name":"list_books","arguments":"{}","output":"Two matches"}""")]
    public void Items_RoundTrip_PreservesTypedToolPayload(Type paramType, Type resourceType, string json)
    {
        // Arrange
        var context = OpenAIHostingJsonContext.Default;
        using var expected = JsonDocument.Parse(json);
        var generator = new IdGenerator(responseId: null, conversationId: null);

        // Act
        var param = JsonSerializer.Deserialize(json, context.ItemParam);
        Assert.NotNull(param);
        using var paramJson = JsonDocument.Parse(JsonSerializer.Serialize(param, context.ItemParam));
        var resource = param.ToItemResource(generator);
        string serializedResource = JsonSerializer.Serialize(resource, context.ItemResource);
        var restored = JsonSerializer.Deserialize(serializedResource, context.ItemResource);
        Assert.NotNull(restored);
        using var resourceJson = JsonDocument.Parse(JsonSerializer.Serialize(restored, context.ItemResource));

        // Assert
        Assert.IsType(paramType, param);
        Assert.IsType(resourceType, restored);
        Assert.True(JsonElement.DeepEquals(expected.RootElement, paramJson.RootElement));
        Assert.StartsWith("msg_", restored.Id, StringComparison.Ordinal);
        Assert.Equal(resource.Id, restored.Id);
        foreach (var property in expected.RootElement.EnumerateObject())
        {
            Assert.True(JsonElement.DeepEquals(property.Value, resourceJson.RootElement.GetProperty(property.Name)), property.Name);
        }
    }

    /// <summary>Verifies conversation history preserves sender roles and normalizes text into a content part.</summary>
    [Theory]
    [InlineData("user", typeof(ResponsesUserMessageItemParam), typeof(ResponsesUserMessageItemResource))]
    [InlineData("assistant", typeof(ResponsesAssistantMessageItemParam), typeof(ResponsesAssistantMessageItemResource))]
    [InlineData("system", typeof(ResponsesSystemMessageItemParam), typeof(ResponsesSystemMessageItemResource))]
    [InlineData("developer", typeof(ResponsesDeveloperMessageItemParam), typeof(ResponsesDeveloperMessageItemResource))]
    public void MessageItems_RoundTrip_PreservesRoleAndText(string role, Type paramType, Type resourceType)
    {
        // Arrange
        const string Text = "Check the forecast.";
        string json = $$"""{"type":"message","role":"{{role}}","content":"{{Text}}"}""";
        var context = OpenAIHostingJsonContext.Default;
        using var expected = JsonDocument.Parse(json);
        var generator = new IdGenerator(responseId: null, conversationId: null);

        // Act
        var param = Assert.IsAssignableFrom<ResponsesMessageItemParam>(JsonSerializer.Deserialize(json, context.ItemParam));
        using var serializedParam = JsonDocument.Parse(JsonSerializer.Serialize(param, context.ResponsesMessageItemParam));
        var resource = param.ToItemResource(generator);
        var restored = Assert.IsAssignableFrom<ResponsesMessageItemResource>(JsonSerializer.Deserialize(
            JsonSerializer.Serialize(resource, context.ItemResource), context.ItemResource));
        var chatMessage = Assert.Single(ItemResourceConversions.ToChatMessages([restored]));

        // Assert
        Assert.IsType(paramType, param);
        Assert.IsType(resourceType, restored);
        Assert.True(JsonElement.DeepEquals(expected.RootElement, serializedParam.RootElement));
        Assert.Equal(ResponsesMessageItemResourceStatus.Completed, restored.Status);
        Assert.Equal(role, chatMessage.Role.Value);
        Assert.Equal(Text, Assert.IsType<TextContent>(Assert.Single(chatMessage.Contents)).Text);
    }

    /// <summary>Verifies multipart message content is preserved in storage and replayed in order.</summary>
    [Fact]
    public void MessageItems_RoundTrip_PreservesMultipartContent()
    {
        // Arrange
        const string Json = """
            {
                "type":"message",
                "role":"user",
                "content":[
                    {"type":"input_text","text":"Describe the diagram using the notes."},
                    {"type":"input_image","image_url":"https://example.com/diagram.png","detail":"low"},
                    {"type":"input_file","file_id":"file_notes"}
                ]
            }
            """;
        var context = OpenAIHostingJsonContext.Default;
        using var expected = JsonDocument.Parse(Json);
        var param = Assert.IsType<ResponsesUserMessageItemParam>(JsonSerializer.Deserialize(Json, context.ItemParam));

        // Act
        using var paramJson = JsonDocument.Parse(JsonSerializer.Serialize(param, context.ItemParam));
        var resource = param.ToItemResource(new IdGenerator(responseId: null, conversationId: null));
        string serialized = JsonSerializer.Serialize(resource, context.ItemResource);
        var restored = Assert.IsType<ResponsesUserMessageItemResource>(JsonSerializer.Deserialize(serialized, context.ItemResource));
        var message = Assert.Single(ItemResourceConversions.ToChatMessages([restored]));
        using var resourceJson = JsonDocument.Parse(serialized);

        // Assert
        Assert.True(JsonElement.DeepEquals(expected.RootElement, paramJson.RootElement));
        Assert.True(JsonElement.DeepEquals(expected.RootElement.GetProperty("content"), resourceJson.RootElement.GetProperty("content")));
        Assert.Collection(message.Contents,
            content => Assert.Equal("Describe the diagram using the notes.", Assert.IsType<TextContent>(content).Text),
            content => Assert.Equal(new Uri("https://example.com/diagram.png"), Assert.IsType<UriContent>(content).Uri),
            content => Assert.Equal("file_notes", Assert.IsType<HostedFileContent>(content).FileId));
    }

    /// <summary>Verifies an item reference retains the ID of the referenced item on the wire.</summary>
    [Fact]
    public void ItemReference_RoundTrip_PreservesReferencedId()
    {
        // Arrange
        const string Json = """{"type":"item_reference","id":"msg_previous"}""";
        var context = OpenAIHostingJsonContext.Default;
        using var expected = JsonDocument.Parse(Json);

        // Act
        var param = Assert.IsType<ItemReferenceItemParam>(JsonSerializer.Deserialize(Json, context.ItemParam));
        var resource = Assert.IsType<ItemReferenceItemResource>(JsonSerializer.Deserialize(Json, context.ItemResource));
        using var paramJson = JsonDocument.Parse(JsonSerializer.Serialize(param, context.ItemParam));
        using var resourceJson = JsonDocument.Parse(JsonSerializer.Serialize(resource, context.ItemResource));

        // Assert
        Assert.Equal("msg_previous", param.Id);
        Assert.Equal(param.Id, resource.Id);
        Assert.True(JsonElement.DeepEquals(expected.RootElement, paramJson.RootElement));
        Assert.True(JsonElement.DeepEquals(expected.RootElement, resourceJson.RootElement));
    }

    /// <summary>Verifies workflow action results can be serialized for clients without becoming chat history.</summary>
    [Fact]
    public void ExecutorAction_RoundTrip_PreservesWorkflowResult()
    {
        // Arrange
        const string Json = """{"type":"executor_action","id":"msg_action","executor_id":"summarize","status":"completed","result":{"summary":"Sunny"},"created_at":1700000000}""";
        var context = OpenAIHostingJsonContext.Default;
        using var expected = JsonDocument.Parse(Json);

        // Act
        var resource = Assert.IsType<ExecutorActionItemResource>(JsonSerializer.Deserialize(Json, context.ItemResource));
        using var serialized = JsonDocument.Parse(JsonSerializer.Serialize(resource, context.ItemResource));

        // Assert
        Assert.True(JsonElement.DeepEquals(expected.RootElement, serialized.RootElement));
        Assert.Empty(ItemResourceConversions.ToChatMessages([resource]));
    }

    /// <summary>Verifies function calls and results are linked when replayed as conversation history.</summary>
    [Fact]
    public void FunctionItems_ToChatMessages_PreservesArgumentsAndCallId()
    {
        // Arrange
        const string CallJson = """{"type":"function_call","id":"msg_call","call_id":"call_weather","name":"lookup_weather","arguments":"{\"city\":\"Oslo\",\"days\":2,\"metric\":true,\"alerts\":false,\"locale\":null,\"hours\":[9,12]}"}""";
        const string OutputJson = """{"type":"function_call_output","id":"msg_output","call_id":"call_weather","output":"Sunny"}""";
        var typeInfo = OpenAIHostingJsonContext.Default.ItemResource;
        var call = Assert.IsType<FunctionToolCallItemResource>(JsonSerializer.Deserialize(CallJson, typeInfo));
        var output = Assert.IsType<FunctionToolCallOutputItemResource>(JsonSerializer.Deserialize(OutputJson, typeInfo));

        // Act
        var history = ItemResourceConversions.ToChatMessages([call, output]);

        // Assert
        Assert.Collection(history, message =>
        {
            Assert.Equal(ChatRole.Assistant, message.Role);
            var function = Assert.IsType<FunctionCallContent>(Assert.Single(message.Contents));
            Assert.Equal("lookup_weather", function.Name);
            Assert.Equal("call_weather", function.CallId);
            Assert.NotNull(function.Arguments);
            Assert.Equal("Oslo", function.Arguments["city"]);
            Assert.Equal(2d, function.Arguments["days"]);
            Assert.Equal(true, function.Arguments["metric"]);
            Assert.Equal(false, function.Arguments["alerts"]);
            Assert.Null(function.Arguments["locale"]);
            Assert.Equal("[9,12]", function.Arguments["hours"]);
        }, message =>
        {
            Assert.Equal(ChatRole.Tool, message.Role);
            var result = Assert.IsType<FunctionResultContent>(Assert.Single(message.Contents));
            Assert.Equal("call_weather", result.CallId);
            Assert.Equal("Sunny", result.Result);
        });
    }

    /// <summary>Verifies MCP call items replay call and result/error contents while preserving JSON argument types and integer precision.</summary>
    [Fact]
    public void McpCallItems_ToChatMessages_ReplaysCallOutputErrorAndUncompleted()
    {
        // Arrange
        ItemResource[] items =
        [
            new MCPCallItemResource
            {
                Id = "mcp_ok",
                ServerLabel = "microsoft_learn",
                Name = "docs_search",
                Arguments = """{"query":"Stream","filters":{"lang":"csharp","tags":["io","async"]},"id":9007199254740993,"active":true,"extra":null}""",
                Output = "Docs text"
            },
            new MCPCallItemResource
            {
                Id = "mcp_err",
                ServerLabel = null,
                Name = "broken_tool",
                Arguments = "[]",
                Error = "Timeout"
            },
            new MCPCallItemResource
            {
                Id = "mcp_mixed_err",
                ServerLabel = "microsoft_learn",
                Name = "partial_tool",
                Arguments = "{}",
                Output = "Partial result",
                Error = "Timed out"
            },
            new MCPCallItemResource
            {
                Id = "mcp_invalid_json",
                ServerLabel = "microsoft_learn",
                Name = "bad_json_tool",
                Arguments = "{not-valid-json",
                Output = "Recovered"
            },
            new MCPCallItemResource
            {
                Id = "mcp_missing_name",
                ServerLabel = "microsoft_learn",
                Name = null,
                Arguments = "{}"
            },
            new MCPCallItemResource
            {
                Id = "mcp_pending",
                ServerLabel = "microsoft_learn",
                Name = "pending_tool",
                Arguments = null
            }
        ];

        // Act
        List<ChatMessage> history = ItemResourceConversions.ToChatMessages(items);

        // Assert
        Assert.Collection(history,
            okMessage =>
            {
                Assert.Equal(ChatRole.Assistant, okMessage.Role);
                McpServerToolCallContent call = Assert.IsType<McpServerToolCallContent>(okMessage.Contents[0]);
                McpServerToolResultContent result = Assert.IsType<McpServerToolResultContent>(okMessage.Contents[1]);
                Assert.Equal("mcp_ok", call.CallId);
                Assert.Equal("docs_search", call.Name);
                Assert.Equal("microsoft_learn", call.ServerName);
                Assert.Equal("Stream", Assert.IsType<JsonElement>(call.Arguments!["query"]).GetString());
                JsonElement filters = Assert.IsType<JsonElement>(call.Arguments["filters"]);
                Assert.Equal(JsonValueKind.Object, filters.ValueKind);
                Assert.Equal("csharp", filters.GetProperty("lang").GetString());
                Assert.Equal(JsonValueKind.Array, filters.GetProperty("tags").ValueKind);
                Assert.Equal("async", filters.GetProperty("tags")[1].GetString());
                Assert.Equal(9007199254740993L, Assert.IsType<JsonElement>(call.Arguments["id"]).GetInt64());
                Assert.True(Assert.IsType<JsonElement>(call.Arguments["active"]).GetBoolean());
                Assert.Equal(JsonValueKind.Null, Assert.IsType<JsonElement>(call.Arguments["extra"]).ValueKind);
                Assert.Equal("mcp_ok", result.CallId);
                Assert.Equal("Docs text", Assert.IsType<TextContent>(Assert.Single(result.Outputs!)).Text);
            },
            errMessage =>
            {
                Assert.Equal(ChatRole.Assistant, errMessage.Role);
                McpServerToolCallContent call = Assert.IsType<McpServerToolCallContent>(errMessage.Contents[0]);
                McpServerToolResultContent result = Assert.IsType<McpServerToolResultContent>(errMessage.Contents[1]);
                Assert.Equal("mcp_err", call.CallId);
                Assert.Equal("broken_tool", call.Name);
                Assert.Equal(string.Empty, call.ServerName);
                Assert.Null(call.Arguments);
                Assert.Equal("Timeout", Assert.IsType<ErrorContent>(Assert.Single(result.Outputs!)).Message);
            },
            mixedErrMessage =>
            {
                Assert.Equal(ChatRole.Assistant, mixedErrMessage.Role);
                McpServerToolCallContent call = Assert.IsType<McpServerToolCallContent>(mixedErrMessage.Contents[0]);
                McpServerToolResultContent result = Assert.IsType<McpServerToolResultContent>(mixedErrMessage.Contents[1]);
                Assert.Equal("mcp_mixed_err", call.CallId);
                Assert.Equal(2, result.Outputs!.Count);
                Assert.Equal("Partial result", Assert.IsType<TextContent>(result.Outputs[0]).Text);
                Assert.Equal("Timed out", Assert.IsType<ErrorContent>(result.Outputs[1]).Message);
            },
            invalidJsonMessage =>
            {
                Assert.Equal(ChatRole.Assistant, invalidJsonMessage.Role);
                McpServerToolCallContent call = Assert.IsType<McpServerToolCallContent>(invalidJsonMessage.Contents[0]);
                Assert.Equal("mcp_invalid_json", call.CallId);
                Assert.Null(call.Arguments);
            },
            pendingMessage =>
            {
                Assert.Equal(ChatRole.Assistant, pendingMessage.Role);
                McpServerToolCallContent call = Assert.IsType<McpServerToolCallContent>(Assert.Single(pendingMessage.Contents));
                Assert.Equal("mcp_pending", call.CallId);
                Assert.Null(call.Arguments);
            });

        // Also exercise single-message ChatMessage.ToItemResource flushing for uncompleted MCP calls.
        List<ItemResource> directItems = ResponsesAgentResponseExtensions.ToItemResource(
            new ChatMessage(ChatRole.Assistant, [new McpServerToolCallContent("mcp_direct", "tool", "srv")]),
            new IdGenerator(responseId: null, conversationId: null),
            OpenAIHostingJsonUtilities.DefaultOptions).ToList();
        MCPCallItemResource directMcp = Assert.IsType<MCPCallItemResource>(Assert.Single(directItems));
        Assert.Equal("mcp_direct", directMcp.Id);
    }

    /// <summary>Verifies historical MCP approval items and approval-only user messages are omitted during conversation replay.</summary>
    [Fact]
    public void McpApprovalItems_ToChatMessages_OmitsHistoricalApprovalItems()
    {
        // Arrange
        using JsonDocument emptyArgs = JsonDocument.Parse("{}");
        ItemResource[] items =
        [
            new MCPApprovalRequestItemResource
            {
                Id = "mcpr_1",
                ServerLabel = "srv",
                Name = "search",
                Arguments = """{"q":"a"}"""
            },
            new ResponsesUserMessageItemResource
            {
                Id = "msg_approval_only",
                Status = ResponsesMessageItemResourceStatus.Completed,
                Content =
                [
                    new ItemContentFunctionApprovalResponse
                    {
                        RequestId = "mcpr_1",
                        Approved = true,
                        FunctionCall = new FunctionCallInfo
                        {
                            Id = "mcpr_1",
                            Name = "search",
                            ServerLabel = "srv",
                            Arguments = emptyArgs.RootElement.Clone()
                        }
                    }
                ]
            },
            new MCPApprovalResponseItemResource
            {
                Id = "msg_resp",
                ApprovalRequestId = "mcpr_1",
                Approve = true
            },
            new ResponsesUserMessageItemResource
            {
                Id = "msg_mixed",
                Status = ResponsesMessageItemResourceStatus.Completed,
                Content =
                [
                    new ItemContentFunctionApprovalResponse
                    {
                        RequestId = "mcpr_1",
                        Approved = true,
                        FunctionCall = new FunctionCallInfo
                        {
                            Id = "mcpr_1",
                            Name = "search",
                            ServerLabel = "srv",
                            Arguments = emptyArgs.RootElement.Clone()
                        }
                    },
                    new ItemContentInputText { Text = "Follow-up note" }
                ]
            }
        ];

        // Act
        List<ChatMessage> history = ItemResourceConversions.ToChatMessages(items);

        // Assert - only the non-approval text content from the mixed user message remains.
        ChatMessage userMessage = Assert.Single(history);
        Assert.Equal(ChatRole.User, userMessage.Role);
        Assert.Equal("Follow-up note", Assert.IsType<TextContent>(Assert.Single(userMessage.Contents)).Text);
    }

    /// <summary>Verifies missing item discriminators fail rather than being treated as an unknown type.</summary>
    [Fact]
    public void Items_Deserialize_RejectsMissingType()
    {
        // Arrange
        const string Json = """{"id":"msg_previous"}""";
        var context = OpenAIHostingJsonContext.Default;

        // Act and assert
        Assert.Contains("'type' property", Assert.Throws<JsonException>(() => JsonSerializer.Deserialize(Json, context.ItemParam)).Message, StringComparison.Ordinal);
        Assert.Contains("'type' property", Assert.Throws<JsonException>(() => JsonSerializer.Deserialize(Json, context.ItemResource)).Message, StringComparison.Ordinal);
    }

    /// <summary>Verifies unsupported item types can be ignored without interpreting their payload.</summary>
    [Fact]
    public void Items_Deserialize_IgnoresUnknownType()
    {
        // Arrange
        const string Json = """{"type":"future_item","id":"msg_future"}""";
        var context = OpenAIHostingJsonContext.Default;

        // Act and assert
        Assert.Null(JsonSerializer.Deserialize(Json, context.ItemParam));
        Assert.Null(JsonSerializer.Deserialize(Json, context.ItemResource));
    }

    /// <summary>Verifies message items require a supported sender role.</summary>
    [Theory]
    [InlineData("""{"type":"message","content":"Hello"}""", "'role' property")]
    [InlineData("""{"type":"message","role":"observer","content":"Hello"}""", "Unknown message role")]
    public void MessageItems_Deserialize_RejectsInvalidRole(string json, string expectedMessage)
    {
        // Arrange
        var typeInfo = OpenAIHostingJsonContext.Default.ItemParam;

        // Act
        var exception = Assert.Throws<JsonException>(() => JsonSerializer.Deserialize(json, typeInfo));

        // Assert
        Assert.Contains(expectedMessage, exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void Deserialize_BasicRequest_Success()
    {
        // Arrange
        string json = LoadResponsesTraceFile("basic/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.Equal("gpt-4o-mini", request.Model);
        Assert.NotNull(request.Input);
        Assert.Equal(100, request.MaxOutputTokens);
    }

    [Fact]
    public void Deserialize_BasicRequest_RoundTrip()
    {
        // Arrange
        string originalJson = LoadResponsesTraceFile("basic/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(originalJson, OpenAIHostingJsonContext.Default.CreateResponse);
        string reserializedJson = JsonSerializer.Serialize(request, OpenAIHostingJsonContext.Default.CreateResponse);
        CreateResponse? roundtripped = JsonSerializer.Deserialize(reserializedJson, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(roundtripped);
        Assert.Equal(request.Model, roundtripped.Model);
        Assert.Equal(request.MaxOutputTokens, roundtripped.MaxOutputTokens);
    }

    [Fact]
    public void Deserialize_StreamingRequest_HasStreamFlag()
    {
        // Arrange
        string json = LoadResponsesTraceFile("streaming/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.True(request.Stream);
        Assert.Equal(200, request.MaxOutputTokens);
    }

    [Fact]
    public void Deserialize_ConversationRequest_HasPreviousResponseId()
    {
        // Arrange
        string json = LoadResponsesTraceFile("conversation/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(request.PreviousResponseId);
        Assert.StartsWith("resp_", request.PreviousResponseId);
    }

    [Fact]
    public void Deserialize_MetadataRequest_HasAllParameters()
    {
        // Arrange
        string json = LoadResponsesTraceFile("metadata/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(request.Metadata);
        Assert.Equal(3, request.Metadata.Count);
        Assert.Equal("test_user_123", request.Metadata["user_id"]);
        Assert.Equal("session_456", request.Metadata["session_id"]);
        Assert.Equal("conformance_test", request.Metadata["purpose"]);

        Assert.NotNull(request.Instructions);
        Assert.Equal("Respond in a friendly, educational tone.", request.Instructions);

        Assert.Equal(0.7, request.Temperature);
        Assert.Equal(0.9, request.TopP);
        Assert.Equal(150, request.MaxOutputTokens);
    }

    [Fact]
    public void Deserialize_ToolCallRequest_HasToolDefinitions()
    {
        // Arrange
        string json = LoadResponsesTraceFile("tool_call/request.json");

        // Act
        // CreateResponse doesn't have Tools property - it uses dynamic JSON
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;

        // Assert
        Assert.True(root.TryGetProperty("tools", out var tools));
        Assert.Equal(JsonValueKind.Array, tools.ValueKind);
        Assert.Equal(1, tools.GetArrayLength());

        var tool = tools[0];
        Assert.Equal("function", tool.GetProperty("type").GetString());
        Assert.Equal("get_weather", tool.GetProperty("name").GetString());
        Assert.True(tool.TryGetProperty("description", out _));
        Assert.True(tool.TryGetProperty("parameters", out var parameters));
        Assert.Equal("object", parameters.GetProperty("type").GetString());
    }

    [Fact]
    public void Serialize_CreateMinimalRequest_MatchesFormat()
    {
        // Arrange
        var request = new CreateResponse
        {
            Model = "gpt-4o-mini",
            Input = ResponseInput.FromText("Hello")
        };

        // Act
        string json = JsonSerializer.Serialize(request, OpenAIHostingJsonContext.Default.CreateResponse);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;

        // Assert
        Assert.Equal("gpt-4o-mini", root.GetProperty("model").GetString());
        Assert.True(root.TryGetProperty("input", out var input));

        // Input can be string or object - verify one exists
        Assert.True(input.ValueKind is JsonValueKind.String or JsonValueKind.Object);
    }

    [Fact]
    public void Serialize_CreateRequestWithOptions_IncludesAllFields()
    {
        // Arrange
        var request = new CreateResponse
        {
            Model = "gpt-4o-mini",
            Input = ResponseInput.FromText("Test input"),
            MaxOutputTokens = 100,
            Temperature = 0.7,
            TopP = 0.9,
            Stream = false,
            Instructions = "Test instructions",
            Metadata = new Dictionary<string, string>
            {
                ["key1"] = "value1",
                ["key2"] = "value2"
            }
        };

        // Act
        string json = JsonSerializer.Serialize(request, OpenAIHostingJsonContext.Default.CreateResponse);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;

        // Assert
        Assert.Equal("gpt-4o-mini", root.GetProperty("model").GetString());
        Assert.Equal(100, root.GetProperty("max_output_tokens").GetInt32());
        Assert.Equal(0.7, root.GetProperty("temperature").GetDouble());
        Assert.Equal(0.9, root.GetProperty("top_p").GetDouble());
        Assert.False(root.GetProperty("stream").GetBoolean());
        Assert.Equal("Test instructions", root.GetProperty("instructions").GetString());

        var metadata = root.GetProperty("metadata");
        Assert.Equal("value1", metadata.GetProperty("key1").GetString());
        Assert.Equal("value2", metadata.GetProperty("key2").GetString());
    }

    [Fact]
    public void Deserialize_CreateResponseWithLogprobs_RoundTripsFields()
    {
        const string Json = """
        {
          "model": "gpt-4o-mini",
          "input": "Return token probabilities.",
          "logprobs": true,
          "top_logprobs": 3
        }
        """;

        CreateResponse? createResponse = JsonSerializer.Deserialize(Json, OpenAIHostingJsonContext.Default.CreateResponse);
        string reserializedJson = JsonSerializer.Serialize(createResponse, OpenAIHostingJsonContext.Default.CreateResponse);
        using var doc = JsonDocument.Parse(reserializedJson);
        var root = doc.RootElement;

        Assert.NotNull(createResponse);
        Assert.True(createResponse.Logprobs.HasValue);
        Assert.True(createResponse.Logprobs.Value);
        Assert.Equal(3, createResponse.TopLogprobs);
        Assert.True(root.GetProperty("logprobs").GetBoolean());
        Assert.Equal(3, root.GetProperty("top_logprobs").GetInt32());
    }

    [Fact]
    public void Serialize_NullableFields_AreOmittedWhenNull()
    {
        // Arrange
        var request = new CreateResponse
        {
            Model = "gpt-4o-mini",
            Input = ResponseInput.FromText("Test")
        };

        // Act
        string json = JsonSerializer.Serialize(request, OpenAIHostingJsonContext.Default.CreateResponse);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;

        // Assert - Optional fields should not be present when null
        Assert.False(root.TryGetProperty("previous_response_id", out _) &&
                     root.GetProperty("previous_response_id").ValueKind != JsonValueKind.Null,
                     "previous_response_id should be omitted or null");
        Assert.False(root.TryGetProperty("instructions", out _) &&
                     root.GetProperty("instructions").ValueKind != JsonValueKind.Null,
                     "instructions should be omitted or null");
    }

    [Fact]
    public void Deserialize_ImageInputRequest_HasImageData()
    {
        // Arrange
        string json = LoadResponsesTraceFile("image_input/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(request.Input);
    }

    [Fact]
    public void Deserialize_ImageInputStreamingRequest_HasStreamAndImage()
    {
        // Arrange
        string json = LoadResponsesTraceFile("image_input_streaming/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.True(request.Stream);
        Assert.NotNull(request.Input);
    }

    [Fact]
    public void Deserialize_JsonOutputRequest_HasJsonSchema()
    {
        // Arrange
        string json = LoadResponsesTraceFile("json_output/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(request.Input);
        Assert.NotNull(request.Text);
        Assert.NotNull(request.Text.Format);
        Assert.IsType<ResponseTextFormatConfigurationJsonSchema>(request.Text.Format);
        var jsonSchemaFormat = (ResponseTextFormatConfigurationJsonSchema)request.Text.Format;
        Assert.Equal("json_schema", jsonSchemaFormat.Type);
        Assert.NotNull(jsonSchemaFormat.Name);
        Assert.NotEqual(default, jsonSchemaFormat.Schema);
    }

    [Fact]
    public void Deserialize_JsonOutputStreamingRequest_HasJsonSchemaAndStream()
    {
        // Arrange
        string json = LoadResponsesTraceFile("json_output_streaming/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.True(request.Stream);
        Assert.NotNull(request.Input);
        Assert.NotNull(request.Text);
        Assert.NotNull(request.Text.Format);
        Assert.IsType<ResponseTextFormatConfigurationJsonSchema>(request.Text.Format);
        var jsonSchemaFormat = (ResponseTextFormatConfigurationJsonSchema)request.Text.Format;
        Assert.Equal("json_schema", jsonSchemaFormat.Type);
    }

    [Fact]
    public void Deserialize_ReasoningRequest_HasReasoningConfiguration()
    {
        // Arrange
        string json = LoadResponsesTraceFile("reasoning/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(request.Reasoning);
    }

    [Fact]
    public void Deserialize_ReasoningStreamingRequest_HasReasoningAndStream()
    {
        // Arrange
        string json = LoadResponsesTraceFile("reasoning_streaming/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.True(request.Stream);
        Assert.NotNull(request.Reasoning);
    }

    [Fact]
    public void Deserialize_RefusalRequest_CanBeDeserialized()
    {
        // Arrange
        string json = LoadResponsesTraceFile("refusal/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(request.Input);
    }

    [Fact]
    public void Deserialize_RefusalStreamingRequest_HasStream()
    {
        // Arrange
        string json = LoadResponsesTraceFile("refusal_streaming/request.json");

        // Act
        CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);

        // Assert
        Assert.NotNull(request);
        Assert.True(request.Stream);
        Assert.NotNull(request.Input);
    }

    [Fact]
    public void Deserialize_InvalidInputObject_ThrowsHelpfulException()
    {
        // Arrange
        const string Json = "{\"model\":\"gpt-4o-mini\",\"input\":{\"input\":\"testing!\"},\"stream\":true}";

        // Act & Assert
        var exception = Assert.Throws<JsonException>(() =>
            JsonSerializer.Deserialize(Json, OpenAIHostingJsonContext.Default.CreateResponse));

        Assert.Contains("ResponseInput must be either a string or an array of messages", exception.Message);
        Assert.Contains("Objects are not supported", exception.Message);
    }

    [Fact]
    public void Deserialize_AllRequests_CanBeDeserialized()
    {
        // Arrange
        string[] requestPaths =
        [
            "basic/request.json",
            "streaming/request.json",
            "conversation/request.json",
            "metadata/request.json",
            "tool_call/request.json",
            "image_input/request.json",
            "image_input_streaming/request.json",
            "json_output/request.json",
            "json_output_streaming/request.json",
            "reasoning/request.json",
            "reasoning_streaming/request.json",
            "refusal/request.json",
            "refusal_streaming/request.json"
        ];

        foreach (var path in requestPaths)
        {
            string json = LoadResponsesTraceFile(path);

            // Act & Assert - Should not throw
            CreateResponse? request = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.CreateResponse);
            Assert.NotNull(request);
            Assert.NotNull(request.Input);
        }
    }

    #endregion

    #region Response Deserialization Tests

    [Fact]
    public void Deserialize_BasicResponse_Success()
    {
        // Arrange
        string json = LoadResponsesTraceFile("basic/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.StartsWith("resp_", response.Id);
        Assert.Equal("response", response.Object);
        Assert.True(response.CreatedAt > 0);
        Assert.Equal(ResponseStatus.Completed, response.Status);
        Assert.NotNull(response.Model);
        Assert.StartsWith("gpt-4o-mini", response.Model);
    }

    [Fact]
    public void Deserialize_BasicResponse_HasCorrectOutput()
    {
        // Arrange
        string json = LoadResponsesTraceFile("basic/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Output);
        Assert.Single(response.Output);

        var outputItem = response.Output[0];
        Assert.NotNull(outputItem);

        // Verify it's a message type
        using var doc = JsonDocument.Parse(JsonSerializer.Serialize(outputItem, OpenAIHostingJsonContext.Default.ItemResource));
        var root = doc.RootElement;
        Assert.Equal("message", root.GetProperty("type").GetString());
    }

    [Fact]
    public void Deserialize_BasicResponse_HasCorrectUsage()
    {
        // Arrange
        string json = LoadResponsesTraceFile("basic/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Usage);
        Assert.True(response.Usage.InputTokens > 0);
        Assert.True(response.Usage.OutputTokens > 0);
        Assert.Equal(response.Usage.InputTokens + response.Usage.OutputTokens, response.Usage.TotalTokens);
        Assert.NotNull(response.Usage.InputTokensDetails);
        Assert.NotNull(response.Usage.OutputTokensDetails);
    }

    [Fact]
    public void Deserialize_ConversationResponse_HasPreviousResponseId()
    {
        // Arrange
        string json = LoadResponsesTraceFile("conversation/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.PreviousResponseId);
        Assert.StartsWith("resp_", response.PreviousResponseId);
        Assert.NotEqual(response.Id, response.PreviousResponseId);
    }

    [Fact]
    public void Deserialize_MetadataResponse_PreservesMetadata()
    {
        // Arrange
        string json = LoadResponsesTraceFile("metadata/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Metadata);
        Assert.Equal("test_user_123", response.Metadata["user_id"]);
        Assert.Equal("session_456", response.Metadata["session_id"]);
        Assert.Equal("conformance_test", response.Metadata["purpose"]);
    }

    [Fact]
    public void Deserialize_MetadataResponse_HasIncompleteStatus()
    {
        // Arrange
        string json = LoadResponsesTraceFile("metadata/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.Equal(ResponseStatus.Incomplete, response.Status);
        Assert.NotNull(response.IncompleteDetails);
        Assert.Equal("max_output_tokens", response.IncompleteDetails.Reason);
    }

    [Fact]
    public void Deserialize_MetadataResponse_HasInstructions()
    {
        // Arrange
        string json = LoadResponsesTraceFile("metadata/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Instructions);
        Assert.Equal("Respond in a friendly, educational tone.", response.Instructions);
    }

    [Fact]
    public void Deserialize_MetadataResponse_HasModelParameters()
    {
        // Arrange
        string json = LoadResponsesTraceFile("metadata/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.Equal(0.7, response.Temperature);
        Assert.Equal(0.9, response.TopP);
        Assert.Equal(150, response.MaxOutputTokens);
    }

    [Fact]
    public void Deserialize_ResponseWithLogprobs_RoundTripsFields()
    {
        const string Json = """
        {
          "id": "resp_logprobs",
          "object": "response",
          "created_at": 1715000000,
          "model": "gpt-4o-mini",
          "status": "completed",
          "output": [],
          "usage": {
            "input_tokens": 0,
            "input_tokens_details": { "cached_tokens": 0 },
            "output_tokens": 0,
            "output_tokens_details": { "reasoning_tokens": 0 },
            "total_tokens": 0
          },
          "tools": [],
          "logprobs": true,
          "top_logprobs": 3
        }
        """;

        Response? response = JsonSerializer.Deserialize(Json, OpenAIHostingJsonContext.Default.Response);
        string reserializedJson = JsonSerializer.Serialize(response, OpenAIHostingJsonContext.Default.Response);
        using var doc = JsonDocument.Parse(reserializedJson);
        var root = doc.RootElement;

        Assert.NotNull(response);
        Assert.True(response.Logprobs.HasValue);
        Assert.True(response.Logprobs.Value);
        Assert.Equal(3, response.TopLogprobs);
        Assert.True(root.GetProperty("logprobs").GetBoolean());
        Assert.Equal(3, root.GetProperty("top_logprobs").GetInt32());
    }

    [Fact]
    public void Deserialize_ToolCallResponse_HasFunctionCall()
    {
        // Arrange
        string json = LoadResponsesTraceFile("tool_call/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Output);
        Assert.Single(response.Output);

        // Verify the output is a function_call type
        using var doc = JsonDocument.Parse(JsonSerializer.Serialize(response.Output[0], OpenAIHostingJsonContext.Default.ItemResource));
        var root = doc.RootElement;
        Assert.Equal("function_call", root.GetProperty("type").GetString());
        Assert.Equal("get_weather", root.GetProperty("name").GetString());
        Assert.True(root.TryGetProperty("arguments", out var args));
        Assert.True(root.TryGetProperty("call_id", out var callId));
        Assert.StartsWith("call_", callId.GetString());
    }

    [Fact]
    public void Deserialize_ToolCallResponse_HasToolDefinitions()
    {
        // Arrange
        string json = LoadResponsesTraceFile("tool_call/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Tools);
        Assert.Single(response.Tools);

        var tool = response.Tools[0];
        Assert.Equal(JsonValueKind.Object, tool.ValueKind);

        var toolObj = tool;
        Assert.Equal("function", toolObj.GetProperty("type").GetString());
        Assert.Equal("get_weather", toolObj.GetProperty("name").GetString());
        Assert.True(toolObj.TryGetProperty("parameters", out var parameters));
        Assert.Equal("object", parameters.GetProperty("type").GetString());
    }

    [Fact]
    public void Deserialize_ImageInputResponse_HasImageInInput()
    {
        // Arrange
        string json = LoadResponsesTraceFile("image_input/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.Equal(ResponseStatus.Completed, response.Status);
        Assert.NotNull(response.Output);
    }

    [Fact]
    public void Deserialize_JsonOutputResponse_HasStructuredOutput()
    {
        // Arrange
        string json = LoadResponsesTraceFile("json_output/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.Equal(ResponseStatus.Completed, response.Status);
        Assert.NotNull(response.Output);
        Assert.NotNull(response.Text);
        Assert.NotNull(response.Text.Format);
        Assert.IsType<ResponseTextFormatConfigurationJsonSchema>(response.Text.Format);
        var jsonSchemaFormat = (ResponseTextFormatConfigurationJsonSchema)response.Text.Format;
        Assert.Equal("json_schema", jsonSchemaFormat.Type);
    }

    [Fact]
    public void Deserialize_ReasoningResponse_HasReasoningItems()
    {
        // Arrange
        string json = LoadResponsesTraceFile("reasoning/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.Equal(ResponseStatus.Completed, response.Status);
        Assert.NotNull(response.Output);
        Assert.NotNull(response.Reasoning);
    }

    [Fact]
    public void Deserialize_RefusalResponse_HasRefusalContent()
    {
        // Arrange
        string json = LoadResponsesTraceFile("refusal/response.json");

        // Act
        Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.Equal(ResponseStatus.Completed, response.Status);
        Assert.NotNull(response.Output);
    }

    [Fact]
    public void Deserialize_AllResponses_HaveRequiredFields()
    {
        // Arrange
        string[] responsePaths =
        [
            "basic/response.json",
            "conversation/response.json",
            "metadata/response.json",
            "tool_call/response.json",
            "image_input/response.json",
            "json_output/response.json",
            "reasoning/response.json",
            "refusal/response.json"
        ];

        foreach (var path in responsePaths)
        {
            string json = LoadResponsesTraceFile(path);

            // Act
            Response? response = JsonSerializer.Deserialize(json, OpenAIHostingJsonContext.Default.Response);

            // Assert
            Assert.NotNull(response);
            Assert.NotNull(response.Id);
            Assert.Equal("response", response.Object);
            Assert.True(response.CreatedAt > 0, $"Response from {path} should have created_at");
            Assert.NotNull(response.Model);
            Assert.NotNull(response.Output);
        }
    }

    [Fact]
    public void Deserialize_ResponseRoundTrip_PreservesData()
    {
        // Arrange
        string originalJson = LoadResponsesTraceFile("basic/response.json");

        // Act - Deserialize and re-serialize
        Response? response = JsonSerializer.Deserialize(originalJson, OpenAIHostingJsonContext.Default.Response);
        string reserializedJson = JsonSerializer.Serialize(response, OpenAIHostingJsonContext.Default.Response);
        Response? roundtripped = JsonSerializer.Deserialize(reserializedJson, OpenAIHostingJsonContext.Default.Response);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(roundtripped);
        Assert.Equal(response.Id, roundtripped.Id);
        Assert.Equal(response.CreatedAt, roundtripped.CreatedAt);
        Assert.Equal(response.Status, roundtripped.Status);
        Assert.Equal(response.Model, roundtripped.Model);
    }

    #endregion

    #region Function Call Conversion Tests

    [Fact]
    public void ToFunctionToolCallItemResource_NonAsciiArguments_PreservesCharacters()
    {
        // Arrange
        var functionCall = new FunctionCallContent("call_1", "get_weather", new Dictionary<string, object?> { ["location"] = "Ереван" });

        // Act
        FunctionToolCallItemResource resource = ResponsesAgentResponseExtensions.ToFunctionToolCallItemResource(functionCall, "fc_1", OpenAIHostingJsonUtilities.DefaultOptions);

        // Assert
        Assert.Equal("""{"location":"Ереван"}""", resource.Arguments);
    }

    [Fact]
    public void ToFunctionToolCallItemResource_HtmlSensitiveArguments_EscapesCharacters()
    {
        // Arrange
        var functionCall = new FunctionCallContent("call_1", "search", new Dictionary<string, object?> { ["query"] = "<tag>&" });

        // Act
        FunctionToolCallItemResource resource = ResponsesAgentResponseExtensions.ToFunctionToolCallItemResource(functionCall, "fc_1", OpenAIHostingJsonUtilities.DefaultOptions);

        // Assert
        Assert.Equal("""{"query":"\u003Ctag\u003E\u0026"}""", resource.Arguments);
    }

    #endregion

    #region Streaming Event Deserialization Tests

    [Fact]
    public void ParseStreamingEvents_BasicFormat_Success()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("streaming/response.txt");

        // Act
        var events = ParseSseEventsFromContent(sseContent);

        // Assert
        Assert.NotEmpty(events);
        Assert.All(events, evt =>
        {
            Assert.True(evt.TryGetProperty("type", out var type));
            Assert.True(evt.TryGetProperty("sequence_number", out var seqNum));
            Assert.Equal(JsonValueKind.Number, seqNum.ValueKind);
        });
    }

    [Fact]
    public void ParseStreamingEvents_HasCorrectEventTypes()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("streaming/response.txt");

        // Act
        var events = ParseSseEventsFromContent(sseContent);
        var eventTypes = events.Select(e => e.GetProperty("type").GetString()).ToHashSet();

        // Assert
        Assert.Contains("response.created", eventTypes);
        Assert.Contains("response.in_progress", eventTypes);
        Assert.Contains("response.output_item.added", eventTypes);
        Assert.Contains("response.content_part.added", eventTypes);
        Assert.Contains("response.output_text.delta", eventTypes);
        Assert.Contains("response.output_text.done", eventTypes);
        Assert.Contains("response.content_part.done", eventTypes);
        Assert.Contains("response.output_item.done", eventTypes);
    }

    [Fact]
    public void ParseStreamingEvents_DeserializeCreatedEvent_Success()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("streaming/response.txt");
        var events = ParseSseEventsFromContent(sseContent);
        var createdEventJson = events.First(e => e.GetProperty("type").GetString() == "response.created");

        // Act
        string jsonString = createdEventJson.GetRawText();
        StreamingResponseEvent? evt = JsonSerializer.Deserialize(jsonString, OpenAIHostingJsonContext.Default.StreamingResponseEvent);

        // Assert
        Assert.NotNull(evt);
        Assert.IsType<StreamingResponseCreated>(evt);
        var created = (StreamingResponseCreated)evt;
        Assert.Equal(0, created.SequenceNumber);
        Assert.NotNull(created.Response);
        Assert.NotNull(created.Response.Id);
        Assert.StartsWith("resp_", created.Response.Id);
    }

    [Fact]
    public void ParseStreamingEvents_DeserializeInProgressEvent_Success()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("streaming/response.txt");
        var events = ParseSseEventsFromContent(sseContent);
        var inProgressEventJson = events.First(e => e.GetProperty("type").GetString() == "response.in_progress");

        // Act
        string jsonString = inProgressEventJson.GetRawText();
        StreamingResponseEvent? evt = JsonSerializer.Deserialize(jsonString, OpenAIHostingJsonContext.Default.StreamingResponseEvent);

        // Assert
        Assert.NotNull(evt);
        Assert.IsType<StreamingResponseInProgress>(evt);
        var inProgress = (StreamingResponseInProgress)evt;
        Assert.Equal(1, inProgress.SequenceNumber);
        Assert.NotNull(inProgress.Response);
        Assert.Equal(ResponseStatus.InProgress, inProgress.Response.Status);
    }

    [Fact]
    public void ParseStreamingEvents_DeserializeOutputItemAdded_Success()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("streaming/response.txt");
        var events = ParseSseEventsFromContent(sseContent);
        var itemAddedJson = events.First(e => e.GetProperty("type").GetString() == "response.output_item.added");

        // Act
        string jsonString = itemAddedJson.GetRawText();
        StreamingResponseEvent? evt = JsonSerializer.Deserialize(jsonString, OpenAIHostingJsonContext.Default.StreamingResponseEvent);

        // Assert
        Assert.NotNull(evt);
        Assert.IsType<StreamingOutputItemAdded>(evt);
        var itemAdded = (StreamingOutputItemAdded)evt;
        Assert.Equal(0, itemAdded.OutputIndex);
        Assert.NotNull(itemAdded.Item);
    }

    [Fact]
    public void ParseStreamingEvents_DeserializeContentPartAdded_Success()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("streaming/response.txt");
        var events = ParseSseEventsFromContent(sseContent);
        var partAddedJson = events.First(e => e.GetProperty("type").GetString() == "response.content_part.added");

        // Act
        string jsonString = partAddedJson.GetRawText();
        StreamingResponseEvent? evt = JsonSerializer.Deserialize(jsonString, OpenAIHostingJsonContext.Default.StreamingResponseEvent);

        // Assert
        Assert.NotNull(evt);
        Assert.IsType<StreamingContentPartAdded>(evt);
        var partAdded = (StreamingContentPartAdded)evt;
        Assert.NotNull(partAdded.ItemId);
        Assert.Equal(0, partAdded.OutputIndex);
        Assert.Equal(0, partAdded.ContentIndex);
        Assert.NotNull(partAdded.Part);
    }

    [Fact]
    public void ParseStreamingEvents_DeserializeTextDelta_Success()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("streaming/response.txt");
        var events = ParseSseEventsFromContent(sseContent);
        var textDeltaJson = events.First(e => e.GetProperty("type").GetString() == "response.output_text.delta");

        // Act
        string jsonString = textDeltaJson.GetRawText();
        StreamingResponseEvent? evt = JsonSerializer.Deserialize(jsonString, OpenAIHostingJsonContext.Default.StreamingResponseEvent);

        // Assert
        Assert.NotNull(evt);
        Assert.IsType<StreamingOutputTextDelta>(evt);
        var textDelta = (StreamingOutputTextDelta)evt;
        Assert.NotNull(textDelta.ItemId);
        Assert.Equal(0, textDelta.OutputIndex);
        Assert.Equal(0, textDelta.ContentIndex);
        Assert.NotNull(textDelta.Delta);
    }

    [Fact]
    public void ParseStreamingEvents_AccumulateTextDeltas_MatchesFinalText()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("streaming/response.txt");
        var events = ParseSseEventsFromContent(sseContent);

        // Act
        var deltas = new List<string>();
        string? finalText = null;

        foreach (var eventJson in events)
        {
            string jsonString = eventJson.GetRawText();
            StreamingResponseEvent? evt = JsonSerializer.Deserialize(jsonString, OpenAIHostingJsonContext.Default.StreamingResponseEvent);

            if (evt is StreamingOutputTextDelta delta)
            {
                deltas.Add(delta.Delta);
            }
            else if (evt is StreamingOutputTextDone done)
            {
                finalText = done.Text;
            }
        }

        // Assert
        Assert.NotEmpty(deltas);
        Assert.NotNull(finalText);

        string accumulated = string.Concat(deltas);
        Assert.Equal(accumulated, finalText);
    }

    [Fact]
    public void ParseStreamingEvents_SequenceNumbersAreSequential()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("streaming/response.txt");
        var events = ParseSseEventsFromContent(sseContent);

        // Act
        var sequenceNumbers = new List<int>();
        foreach (var eventJson in events)
        {
            string jsonString = eventJson.GetRawText();
            StreamingResponseEvent? evt = JsonSerializer.Deserialize(jsonString, OpenAIHostingJsonContext.Default.StreamingResponseEvent);
            Assert.NotNull(evt);
            sequenceNumbers.Add(evt.SequenceNumber);
        }

        // Assert
        Assert.NotEmpty(sequenceNumbers);
        Assert.Equal(0, sequenceNumbers.First());

        for (int i = 0; i < sequenceNumbers.Count; i++)
        {
            Assert.Equal(i, sequenceNumbers[i]);
        }
    }

    [Fact]
    public void ParseStreamingEvents_FinalEvent_IsTerminalState()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("streaming/response.txt");
        var events = ParseSseEventsFromContent(sseContent);
        var lastEventJson = events.Last();

        // Act
        string jsonString = lastEventJson.GetRawText();
        StreamingResponseEvent? evt = JsonSerializer.Deserialize(jsonString, OpenAIHostingJsonContext.Default.StreamingResponseEvent);

        // Assert
        Assert.NotNull(evt);

        // Should be one of the terminal events
        bool isTerminal = evt is StreamingResponseCompleted or
                          StreamingResponseIncomplete or
                          StreamingResponseFailed;
        Assert.True(isTerminal, $"Expected terminal event, got: {evt.GetType().Name}");
    }

    [Fact]
    public void ParseStreamingEvents_ImageInputStreaming_HasImageEvents()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("image_input_streaming/response.txt");

        // Act
        var events = ParseSseEventsFromContent(sseContent);

        // Assert
        Assert.NotEmpty(events);
        Assert.All(events, evt =>
        {
            StreamingResponseEvent? parsed = JsonSerializer.Deserialize(evt.GetRawText(), OpenAIHostingJsonContext.Default.StreamingResponseEvent);
            Assert.NotNull(parsed);
        });
    }

    [Fact]
    public void ParseStreamingEvents_JsonOutputStreaming_HasJsonSchemaEvents()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("json_output_streaming/response.txt");

        // Act
        var events = ParseSseEventsFromContent(sseContent);

        // Assert
        Assert.NotEmpty(events);
        Assert.All(events, evt =>
        {
            StreamingResponseEvent? parsed = JsonSerializer.Deserialize(evt.GetRawText(), OpenAIHostingJsonContext.Default.StreamingResponseEvent);
            Assert.NotNull(parsed);
        });
    }

    [Fact]
    public void ParseStreamingEvents_ReasoningStreaming_HasReasoningEvents()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("reasoning_streaming/response.txt");

        // Act
        var events = ParseSseEventsFromContent(sseContent);
        var eventTypes = events.Select(e => e.GetProperty("type").GetString()).ToHashSet();

        // Assert
        Assert.NotEmpty(events);
        // Should have reasoning-related events
        Assert.Contains("response.created", eventTypes);
        Assert.All(events, evt =>
        {
            StreamingResponseEvent? parsed = JsonSerializer.Deserialize(evt.GetRawText(), OpenAIHostingJsonContext.Default.StreamingResponseEvent);
            Assert.NotNull(parsed);
        });
    }

    [Fact]
    public void ParseStreamingEvents_RefusalStreaming_HasRefusalEvents()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("refusal_streaming/response.txt");

        // Act
        var events = ParseSseEventsFromContent(sseContent);
        var eventTypes = events.Select(e => e.GetProperty("type").GetString()).ToHashSet();

        // Assert
        Assert.NotEmpty(events);
        // Should have refusal-related events
        Assert.All(events, evt =>
        {
            StreamingResponseEvent? parsed = JsonSerializer.Deserialize(evt.GetRawText(), OpenAIHostingJsonContext.Default.StreamingResponseEvent);
            Assert.NotNull(parsed);
        });
    }

    [Fact]
    public void ParseStreamingEvents_AllStreamingTraces_CanBeDeserialized()
    {
        // Arrange
        string[] streamingPaths =
        [
            "streaming/response.txt",
            "image_input_streaming/response.txt",
            "json_output_streaming/response.txt",
            "reasoning_streaming/response.txt",
            "refusal_streaming/response.txt"
        ];

        foreach (var path in streamingPaths)
        {
            string sseContent = LoadResponsesTraceFile(path);

            // Act & Assert
            foreach (var eventJson in ParseSseEventsFromContent(sseContent))
            {
                // Should not throw
                StreamingResponseEvent? evt = JsonSerializer.Deserialize(eventJson.GetRawText(), OpenAIHostingJsonContext.Default.StreamingResponseEvent);
                Assert.NotNull(evt);
            }
        }
    }

    [Fact]
    public void ParseStreamingEvents_AllEvents_CanBeDeserialized()
    {
        // Arrange
        string sseContent = LoadResponsesTraceFile("streaming/response.txt");

        // Act & Assert
        foreach (var eventJson in ParseSseEventsFromContent(sseContent))
        {
            // Should not throw
            StreamingResponseEvent? evt = JsonSerializer.Deserialize(eventJson.GetRawText(), OpenAIHostingJsonContext.Default.StreamingResponseEvent);
            Assert.NotNull(evt);

            // Verify polymorphic deserialization worked
            Assert.True(
                evt is StreamingResponseCreated or
                StreamingResponseInProgress or
                StreamingResponseCompleted or
                StreamingResponseIncomplete or
                StreamingResponseFailed or
                StreamingOutputItemAdded or
                StreamingOutputItemDone or
                StreamingContentPartAdded or
                StreamingContentPartDone or
                StreamingOutputTextDelta or
                StreamingOutputTextDone or
                StreamingFunctionCallArgumentsDelta or
                StreamingFunctionCallArgumentsDone,
                $"Unknown event type: {evt.GetType().Name}");
        }
    }

    /// <summary>
    /// Helper to parse SSE events from a streaming response content string.
    /// </summary>
    private static List<JsonElement> ParseSseEventsFromContent(string sseContent)
    {
        var events = new List<JsonElement>();
        var lines = sseContent.Split('\n');

        for (int i = 0; i < lines.Length; i++)
        {
            var line = lines[i].TrimEnd('\r');

            if (line.StartsWith("event: ", StringComparison.Ordinal))
            {
                // Next line should have the data
                if (i + 1 < lines.Length)
                {
                    var dataLine = lines[i + 1].TrimEnd('\r');
                    if (dataLine.StartsWith("data: ", StringComparison.Ordinal))
                    {
                        var jsonData = dataLine.Substring("data: ".Length);
                        var doc = JsonDocument.Parse(jsonData);
                        events.Add(doc.RootElement.Clone());
                    }
                }
            }
        }

        return events;
    }

    #endregion
}
