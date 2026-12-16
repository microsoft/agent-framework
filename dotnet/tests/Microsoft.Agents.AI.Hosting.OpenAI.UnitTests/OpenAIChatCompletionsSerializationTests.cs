// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using Microsoft.Agents.AI.Hosting.OpenAI.ChatCompletions.Converters;
using Microsoft.Agents.AI.Hosting.OpenAI.ChatCompletions.Models;
using Microsoft.Agents.AI.Hosting.OpenAI.Tests;
using Microsoft.Extensions.AI;
using ChatCompletionsAgentResponseExtensions = Microsoft.Agents.AI.Hosting.OpenAI.ChatCompletions.AgentResponseExtensions;

namespace Microsoft.Agents.AI.Hosting.OpenAI.UnitTests;

/// <summary>
/// Tests for OpenAI ChatCompletions API model serialization and deserialization.
/// These tests verify that our models correctly serialize to and deserialize from JSON
/// matching the OpenAI wire format, without testing actual API implementation behavior.
/// </summary>
public sealed class OpenAIChatCompletionsSerializationTests : ConformanceTestBase
{
    /// <summary>Verifies multipart requests retain their wire representation and map each supported attachment.</summary>
    [Fact]
    public void MultipartMessage_RoundTrip_PreservesAttachmentKindsAndOrder()
    {
        // Arrange
        const string Json = """
            {"role":"user","content":[
                {"type":"image_url","image_url":{"url":"https://example.com/diagram.WEBP"}},
                {"type":"image_url","image_url":{"url":"data:image/png;base64,AQI="}},
                {"type":"input_audio","input_audio":{"data":"data:;base64,AQI=","format":"WAV"}},
                {"type":"file","file":{"file_id":"file_notes"}},
                {"type":"file","file":{"file_data":"data:;base64,AQI=","filename":"notes.txt"}}
            ]}
            """;
        var typeInfo = ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletionRequestMessage;
        using var expected = JsonDocument.Parse(Json);

        // Act
        var request = JsonSerializer.Deserialize(Json, typeInfo);
        Assert.NotNull(request);
        using var serialized = JsonDocument.Parse(JsonSerializer.Serialize(request, typeInfo));
        ChatMessage message = request.ToChatMessage();

        // Assert
        Assert.True(JsonElement.DeepEquals(expected.RootElement, serialized.RootElement));
        Assert.Collection(message.Contents,
            content =>
            {
                var image = Assert.IsType<UriContent>(content);
                Assert.Equal(new Uri("https://example.com/diagram.WEBP"), image.Uri);
                Assert.Equal("image/webp", image.MediaType);
            },
            content =>
            {
                var image = Assert.IsType<DataContent>(content);
                Assert.Equal("image/*", image.MediaType);
                Assert.Equal("AQI=", image.Base64Data.ToString());
            },
            content =>
            {
                var audio = Assert.IsType<DataContent>(content);
                Assert.Equal("audio/wav", audio.MediaType);
                Assert.Equal("AQI=", audio.Base64Data.ToString());
            },
            content => Assert.Equal("file_notes", Assert.IsType<HostedFileContent>(content).FileId),
            content =>
            {
                var file = Assert.IsType<DataContent>(content);
                Assert.Equal("application/octet-stream", file.MediaType);
                Assert.Equal("notes.txt", file.Name);
                Assert.Equal("AQI=", file.Base64Data.ToString());
            });
    }

    /// <summary>Image URLs keep their original address and convey a media type to the receiving agent.</summary>
    [Theory]
    [InlineData("map.PNG", "image/png")]
    [InlineData("map.JPG", "image/jpeg")]
    [InlineData("map.JPEG", "image/jpeg")]
    [InlineData("map.GIF", "image/gif")]
    [InlineData("map.BMP", "image/bmp")]
    [InlineData("map", "image/*")]
    public void MultipartImage_MapsMediaTypeFromUrl(string file, string expectedMediaType)
    {
        // Arrange
        string url = $"https://example.com/{file}";
        string json = $$$"""{"role":"user","content":[{"type":"image_url","image_url":{"url":"{{{url}}}"}}]}""";
        var typeInfo = ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletionRequestMessage;
        var request = JsonSerializer.Deserialize(json, typeInfo);
        Assert.NotNull(request);

        // Act
        var message = request.ToChatMessage();

        // Assert
        var image = Assert.IsType<UriContent>(Assert.Single(message.Contents));
        Assert.Equal(new Uri(url), image.Uri);
        Assert.Equal(expectedMediaType, image.MediaType);
    }

    /// <summary>Audio format hints are normalized without changing the original bytes.</summary>
    [Theory]
    [InlineData("MP3", "audio/mpeg")]
    [InlineData("OPUS", "audio/opus")]
    [InlineData("AAC", "audio/aac")]
    [InlineData("FLAC", "audio/flac")]
    [InlineData("PCM16", "audio/pcm")]
    [InlineData("other", "audio/*")]
    public void MultipartAudio_NormalizesFormatWithoutChangingData(string format, string expectedMediaType)
    {
        // Arrange
        string json = $$$"""{"role":"user","content":[{"type":"input_audio","input_audio":{"data":"data:;base64,AQI=","format":"{{{format}}}"}}]}""";
        var typeInfo = ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletionRequestMessage;
        var request = JsonSerializer.Deserialize(json, typeInfo);
        Assert.NotNull(request);

        // Act
        var message = request.ToChatMessage();

        // Assert
        var audio = Assert.IsType<DataContent>(Assert.Single(message.Contents));
        Assert.Equal(expectedMediaType, audio.MediaType);
        Assert.Equal(new byte[] { 1, 2 }, audio.Data.ToArray());
    }

    /// <summary>Verifies output choices preserve media and citations while omitting internal tool results.</summary>
    [Fact]
    public void ToChatCompletion_MapsAttachmentsAndExpandsCitationRegions()
    {
        // Arrange
        var source = new Uri("https://example.com/source");
        var text = new TextContent("One and two")
        {
            Annotations =
            [
                new CitationAnnotation
                {
                    Title = "Source",
                    Url = source,
                    AnnotatedRegions =
                    [
                        new TextSpanAnnotatedRegion { StartIndex = 0, EndIndex = 3 },
                        new TextSpanAnnotatedRegion { StartIndex = 8, EndIndex = 11 },
                        new TextSpanAnnotatedRegion { StartIndex = 4 }
                    ]
                },
                new CitationAnnotation { Title = "General reference", Url = source }
            ]
        };
        var response = new AgentResponse(new ChatMessage(ChatRole.Assistant,
        [
            text,
            new FunctionResultContent("call_notes", "internal result"),
            new DataContent(new byte[] { 1, 2 }, "image/png"),
            new UriContent(source, "image/png"),
            new DataContent(new byte[] { 1, 2 }, "audio/wav") { Name = "audio_intro" },
            new DataContent(new byte[] { 1, 2 }, "application/octet-stream"),
            new HostedFileContent("file_notes")
        ]))
        {
            CreatedAt = DateTimeOffset.FromUnixTimeSeconds(1700000000),
            FinishReason = ChatFinishReason.Length,
            Usage = new UsageDetails
            {
                InputTokenCount = 8,
                OutputTokenCount = 4,
                TotalTokenCount = 12,
                AdditionalCounts = new() { ["InputTokenDetails.CachedTokenCount"] = 2 }
            }
        };
        var request = new CreateChatCompletion { Model = "test-model", Messages = [], ServiceTier = "flex" };

        // Act
        var completion = ChatCompletionsAgentResponseExtensions.ToChatCompletion(response, request);

        // Assert
        Assert.Equal(1700000000, completion.Created);
        Assert.Equal("test-model", completion.Model);
        Assert.Equal("flex", completion.ServiceTier);
        Assert.NotNull(completion.Usage);
        Assert.Equal(8, completion.Usage.PromptTokens);
        Assert.Equal(4, completion.Usage.CompletionTokens);
        Assert.Equal(12, completion.Usage.TotalTokens);
        Assert.Equal(2, completion.Usage.PromptTokensDetails.CachedTokens);
        Assert.Equal(0, completion.Usage.CompletionTokensDetails.ReasoningTokens);
        Assert.Equal([0, 1, 2, 3, 4, 5], completion.Choices.Select(choice => choice.Index));
        Assert.All(completion.Choices, choice =>
        {
            Assert.Equal("assistant", choice.Message.Role);
            Assert.Equal("length", choice.FinishReason);
        });
        Assert.Collection(completion.Choices.Select(choice => choice.Message),
            message =>
            {
                Assert.Equal("One and two", message.Content);
                Assert.NotNull(message.Annotations);
                Assert.Equal(
                    [("Source", source.AbsoluteUri, 0, 3),
                     ("Source", source.AbsoluteUri, 8, 11),
                     ("General reference", source.AbsoluteUri, null, null)],
                    message.Annotations.Select(annotation =>
                    {
                        var citation = Assert.IsType<AnnotationUrlCitation>(annotation.AnnotationUrlCitation);
                        return (citation.Title, citation.Url, citation.StartIndex, citation.EndIndex);
                    }));
            },
            message => Assert.Equal("AQI=", message.Content),
            message => Assert.Equal(source.AbsoluteUri, message.Content),
            message =>
            {
                Assert.NotNull(message.Audio);
                Assert.Equal("audio_intro", message.Audio.Id);
                Assert.Equal("AQI=", message.Audio.Data);
            },
            message => Assert.Equal("AQI=", message.Content),
            message => Assert.Equal("file_notes", message.Content));
    }

    /// <summary>Chat completions still emit numeric usage when the agent reports no token counts.</summary>
    [Fact]
    public void ToChatCompletion_WithoutAgentUsage_EmitsZeroTokenCounts()
    {
        // Arrange
        var response = new AgentResponse(new ChatMessage(ChatRole.Assistant, "Hello."));
        var request = new CreateChatCompletion { Model = "test-model", Messages = [] };
        var typeInfo = ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletion;
        using var expected = JsonDocument.Parse("""
            {
                "completion_tokens": 0,
                "prompt_tokens": 0,
                "total_tokens": 0,
                "completion_tokens_details": {
                    "accepted_prediction_tokens": 0,
                    "audio_tokens": 0,
                    "reasoning_tokens": 0,
                    "rejected_prediction_tokens": 0
                },
                "prompt_tokens_details": { "audio_tokens": 0, "cached_tokens": 0 }
            }
            """);

        // Act
        var completion = ChatCompletionsAgentResponseExtensions.ToChatCompletion(response, request);
        using var serialized = JsonDocument.Parse(JsonSerializer.Serialize(completion, typeInfo));

        // Assert
        var usage = serialized.RootElement.GetProperty("usage");
        Assert.True(JsonElement.DeepEquals(expected.RootElement, usage), $"Unexpected usage: {usage}");
    }

    #region Request Deserialization Tests

    /// <summary>Request mapping preserves function schemas and custom tool format data in tool order.</summary>
    [Fact]
    public void ToRequestInfo_ProjectsFunctionAndCustomToolDeclarations()
    {
        // Arrange
        const string Tools = """
            [
              {"type":"function","function":{"name":"lookup_weather","description":"Look up a forecast",
                "parameters":{"type":"object","properties":{"city":{"type":"string"}}}}},
              {"type":"function","function":{"name":"current_temperature"}},
              {"type":"custom","custom":{"name":"draw_chart","description":"Draw a plot",
                "format":{"type":"grammar","syntax":"lark","definition":"start: \"bar\""}}},
              {"type":"custom","custom":{"name":"add_note"}}
            ]
            """;
        string json = CreateRequestJson("tools", Tools);
        var typeInfo = ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion;

        // Act
        var request = JsonSerializer.Deserialize(json, typeInfo);
        Assert.NotNull(request);
        var mapped = request.ToRequestInfo();

        // Assert
        Assert.NotNull(mapped.Tools);
        Assert.Collection(mapped.Tools,
            tool =>
            {
                var function = Assert.IsType<AIFunctionDeclaration>(tool, exactMatch: false);
                Assert.Equal("lookup_weather", function.Name);
                Assert.Equal("Look up a forecast", function.Description);
                Assert.Equal("string", function.JsonSchema.GetProperty("properties").GetProperty("city").GetProperty("type").GetString());
            },
            tool =>
            {
                var function = Assert.IsType<AIFunctionDeclaration>(tool, exactMatch: false);
                Assert.Equal("current_temperature", function.Name);
                Assert.False(function.JsonSchema.TryGetProperty("properties", out _));
            },
            tool =>
            {
                var custom = Assert.IsType<CustomAITool>(tool);
                Assert.Equal("draw_chart", custom.Name);
                Assert.Equal("Draw a plot", custom.Description);
                Assert.Equal("lark", Assert.IsType<JsonElement>(custom.AdditionalProperties["syntax"]).GetString());
                Assert.Equal("start: \"bar\"", Assert.IsType<JsonElement>(custom.AdditionalProperties["definition"]).GetString());
            },
            tool =>
            {
                var custom = Assert.IsType<CustomAITool>(tool);
                Assert.Equal("add_note", custom.Name);
                Assert.Empty(custom.Description);
                Assert.Empty(custom.AdditionalProperties);
            });
    }

    /// <summary>Verifies tool selections retain their wire shape and reach the request mapping callback.</summary>
    [Theory]
    [InlineData("\"auto\"", "auto")]
    [InlineData("\"none\"", "none")]
    [InlineData("\"required\"", "required")]
    [InlineData("""{"type":"function","function":{"name":"lookup_weather"}}""", "required", "lookup_weather")]
    [InlineData("""{"type":"custom","custom":{"name":"draw_chart"}}""", "required", "draw_chart")]
    [InlineData("""{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","function":{"name":"lookup_weather"}}]}}""", "auto")]
    [InlineData("""{"type":"allowed_tools","allowed_tools":{"mode":"required","tools":[{"type":"function","function":{"name":"lookup_weather"}}]}}""", "required")]
    public void ToolChoice_RoundTrip_PreservesSelection(string toolChoiceJson, string mode, string? toolName = null)
    {
        // Arrange
        string json = CreateRequestJson("tool_choice", toolChoiceJson);
        var typeInfo = ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion;
        using var expected = JsonDocument.Parse(toolChoiceJson);
        ChatToolMode expectedMode = mode switch
        {
            "auto" => ChatToolMode.Auto,
            "none" => ChatToolMode.None,
            _ when toolName is not null => ChatToolMode.RequireSpecific(toolName),
            _ => ChatToolMode.RequireAny,
        };

        // Act
        var request = JsonSerializer.Deserialize(json, typeInfo);
        Assert.NotNull(request);
        using var serialized = JsonDocument.Parse(JsonSerializer.Serialize(request, typeInfo));

        // Assert
        Assert.Equal(expectedMode, request.ToRequestInfo().ToolChoice);
        Assert.True(JsonElement.DeepEquals(expected.RootElement, serialized.RootElement.GetProperty("tool_choice")));
    }

    /// <summary>Unrecognized mode values can round-trip without selecting a behavior for the underlying agent.</summary>
    [Theory]
    [InlineData("\"future_mode\"")]
    [InlineData("""{"type":"allowed_tools","allowed_tools":{"mode":"future_mode","tools":[{"type":"function","function":{"name":"lookup_weather"}}]}}""")]
    public void ToolChoice_WithUnrecognizedMode_PreservesWireValueWithoutMapping(string toolChoiceJson)
    {
        // Arrange
        string json = CreateRequestJson("tool_choice", toolChoiceJson);
        var typeInfo = ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion;
        using var expected = JsonDocument.Parse(toolChoiceJson);

        // Act
        var request = JsonSerializer.Deserialize(json, typeInfo);
        Assert.NotNull(request);
        using var serialized = JsonDocument.Parse(JsonSerializer.Serialize(request, typeInfo));

        // Assert
        Assert.Null(request.ToRequestInfo().ToolChoice);
        Assert.True(JsonElement.DeepEquals(expected.RootElement, serialized.RootElement.GetProperty("tool_choice")));
    }

    /// <summary>Verifies unsupported or incomplete tool choices fail at the request boundary.</summary>
    [Theory]
    [InlineData("""{"function":{"name":"lookup_weather"}}""", "'type' property")]
    [InlineData("""{"type":"unknown"}""", "Unknown tool choice type")]
    [InlineData("[]", "Unexpected token type")]
    public void ToolChoice_Deserialize_RejectsInvalidShape(string toolChoiceJson, string expectedMessage)
    {
        // Arrange
        string json = CreateRequestJson("tool_choice", toolChoiceJson);

        // Act
        var exception = Assert.Throws<JsonException>(() => JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion));

        // Assert
        Assert.Contains(expectedMessage, exception.Message, StringComparison.Ordinal);
    }

    /// <summary>Verifies stop sequences are forwarded in order and null leaves the default unset.</summary>
    [Theory]
    [InlineData("null", null)]
    [InlineData("\"END\"", new[] { "END" })]
    [InlineData("[]", new[] { "" })]
    [InlineData("""["END","[DONE]","\n\n","---"]""", new[] { "END", "[DONE]", "\n\n", "---" })]
    public void StopSequences_Deserialize_PreservesOrder(string stopJson, string[]? expectedStops)
    {
        // Arrange
        string json = CreateRequestJson("stop", stopJson);
        var typeInfo = ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion;

        // Act
        var request = JsonSerializer.Deserialize(json, typeInfo);
        Assert.NotNull(request);
        var actualStops = request.ToRequestInfo().StopSequences;

        // Assert
        Assert.Equal(expectedStops, actualStops);
    }

    /// <summary>Verifies the single-stop form remains a JSON string when serialized.</summary>
    [Fact]
    public void StopSequences_RoundTrip_PreservesStringShape()
    {
        // Arrange
        string json = CreateRequestJson("stop", "\"END\"");
        var typeInfo = ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion;
        var request = JsonSerializer.Deserialize(json, typeInfo);
        Assert.NotNull(request);

        // Act
        using var serialized = JsonDocument.Parse(JsonSerializer.Serialize(request, typeInfo));

        // Assert
        Assert.Equal("END", serialized.RootElement.GetProperty("stop").GetString());
    }

    /// <summary>Verifies malformed stop sequence shapes are rejected.</summary>
    [Theory]
    [InlineData("42")]
    [InlineData("""["END",42]""")]
    public void StopSequences_Deserialize_RejectsNonStringValues(string stopJson)
    {
        // Arrange
        string json = CreateRequestJson("stop", stopJson);

        // Act and assert
        Assert.Throws<JsonException>(() => JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion));
    }

    /// <summary>Verifies the API limit of four stop sequences is enforced.</summary>
    [Fact]
    public void StopSequences_Deserialize_RejectsMoreThanFourStops()
    {
        // Arrange
        string json = CreateRequestJson("stop", """["A","B","C","D","E"]""");

        // Act and assert
        Assert.Throws<ArgumentException>(() => JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion));
    }

    /// <summary>Verifies structured-output options retain their selected wire format.</summary>
    [Theory]
    [InlineData("""{"type":"text"}""", typeof(ChatResponseFormatText))]
    [InlineData("""{"type":"json_object"}""", typeof(ChatResponseFormatJson))]
    [InlineData("""{"type":"json_schema","json_schema":{"name":"forecast","description":"The weather forecast","strict":true,"schema":{"type":"object","properties":{"forecast":{"type":"string"}},"required":["forecast"],"additionalProperties":false}}}""", typeof(ChatResponseFormatJson), "forecast")]
    public void ResponseFormat_RoundTrip_PreservesSelectedFormat(string formatJson, Type expectedFormatType, string? schemaName = null)
    {
        // Arrange
        string json = CreateRequestJson("response_format", formatJson);
        var typeInfo = ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion;
        using var expected = JsonDocument.Parse(formatJson);

        // Act
        var request = JsonSerializer.Deserialize(json, typeInfo);
        Assert.NotNull(request);
        using var serialized = JsonDocument.Parse(JsonSerializer.Serialize(request, typeInfo));

        // Assert
        var format = request.ToRequestInfo().ResponseFormat;
        Assert.IsType(expectedFormatType, format);
        if (format is ChatResponseFormatJson jsonFormat)
        {
            Assert.Equal(schemaName, jsonFormat.SchemaName);
        }

        Assert.True(JsonElement.DeepEquals(expected.RootElement, serialized.RootElement.GetProperty("response_format")));
    }

    /// <summary>Invalid response-format selections report why they cannot be applied.</summary>
    [Theory]
    [InlineData("[]", "Unexpected token type")]
    [InlineData("{}", "must have a 'type' property")]
    [InlineData("""{"type":"unknown"}""", "Unknown response format type: unknown")]
    public void ResponseFormat_Deserialize_RejectsInvalidShape(string formatJson, string expectedMessage)
    {
        // Arrange
        string json = CreateRequestJson("response_format", formatJson);
        var typeInfo = ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion;

        // Act
        var exception = Assert.Throws<JsonException>(() => JsonSerializer.Deserialize(json, typeInfo));

        // Assert
        Assert.Equal("$.response_format", exception.Path);
        Assert.Contains(expectedMessage, exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void Deserialize_BasicRequest_Success()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("basic/request.json");

        // Act
        CreateChatCompletion? request = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion);

        // Assert
        Assert.NotNull(request);
        Assert.Equal("gpt-4o-mini", request.Model);
        Assert.NotNull(request.Messages);
        Assert.True(request.Messages.Count > 0);
        Assert.Equal(100, request.MaxCompletionTokens);
    }

    [Fact]
    public void Deserialize_BasicRequest_RoundTrip()
    {
        // Arrange
        string originalJson = LoadChatCompletionsTraceFile("basic/request.json");

        // Act
        CreateChatCompletion? request = JsonSerializer.Deserialize(originalJson, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion);
        string reserializedJson = JsonSerializer.Serialize(request, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion);
        CreateChatCompletion? roundtripped = JsonSerializer.Deserialize(reserializedJson, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(roundtripped);
        Assert.Equal(request.Model, roundtripped.Model);
        Assert.Equal(request.MaxCompletionTokens, roundtripped.MaxCompletionTokens);
        Assert.Equal(request.Messages.Count, roundtripped.Messages.Count);
    }

    [Fact]
    public void Deserialize_BasicRequest_HasMessages()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("basic/request.json");

        // Act
        CreateChatCompletion? request = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(request.Messages);
        Assert.Single(request.Messages);

        var message = request.Messages[0];
        Assert.Equal("user", message.Role);
        Assert.NotNull(message.Content);
    }

    [Fact]
    public void Deserialize_StreamingRequest_HasStreamFlag()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("streaming/request.json");

        // Act
        CreateChatCompletion? request = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion);

        // Assert
        Assert.NotNull(request);
        Assert.True(request.Stream);
        Assert.Equal(150, request.MaxCompletionTokens);
    }

    [Fact]
    public void Deserialize_SystemMessageRequest_HasSystemRole()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("system_message/request.json");

        // Act
        CreateChatCompletion? request = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(request.Messages);
        Assert.True(request.Messages.Count >= 2);
        Assert.Equal("system", request.Messages[0].Role);
        Assert.Equal("user", request.Messages[1].Role);
    }

    [Fact]
    public void Deserialize_MultiTurnRequest_HasMultipleMessages()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("multi_turn/request.json");

        // Act
        CreateChatCompletion? request = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(request.Messages);
        Assert.True(request.Messages.Count >= 3);
        Assert.Equal("user", request.Messages[0].Role);
        Assert.Equal("assistant", request.Messages[1].Role);
        Assert.Equal("user", request.Messages[2].Role);
    }

    [Fact]
    public void Deserialize_FunctionCallingRequest_HasTools()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("function_calling/request.json");

        // Act
        CreateChatCompletion? request = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(request.Tools);
        Assert.Single(request.Tools);
        Assert.NotNull(request.ToolChoice?.Mode);
        Assert.Equal("auto", request.ToolChoice.Mode);
    }

    [Fact]
    public void Deserialize_JsonModeRequest_HasResponseFormat()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("json_mode/request.json");

        // Act
        CreateChatCompletion? request = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion);

        // Assert
        Assert.NotNull(request);
        Assert.NotNull(request.ResponseFormat);
    }

    [Fact]
    public void Deserialize_AllRequests_CanBeDeserialized()
    {
        // Arrange
        string[] requestPaths =
        [
            "basic/request.json",
            "streaming/request.json",
            "system_message/request.json",
            "multi_turn/request.json",
            "function_calling/request.json",
            "json_mode/request.json"
        ];

        foreach (var path in requestPaths)
        {
            string json = LoadChatCompletionsTraceFile(path);

            // Act & Assert - Should not throw
            CreateChatCompletion? request = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.CreateChatCompletion);
            Assert.NotNull(request);
            Assert.NotNull(request.Messages);
            Assert.True(request.Messages.Count > 0, $"Request from {path} should have messages");
        }
    }

    #endregion

    #region Response Deserialization Tests

    [Fact]
    public void Deserialize_BasicResponse_Success()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("basic/response.json");

        // Act
        ChatCompletion? response = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletion);

        // Assert
        Assert.NotNull(response);
        Assert.StartsWith("chatcmpl-", response.Id);
        Assert.Equal("chat.completion", response.Object);
        Assert.True(response.Created > 0);
        Assert.NotNull(response.Model);
        Assert.StartsWith("gpt-4o-mini", response.Model);
    }

    [Fact]
    public void Deserialize_BasicResponse_HasChoices()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("basic/response.json");

        // Act
        ChatCompletion? response = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletion);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Choices);
        Assert.Single(response.Choices);

        var choice = response.Choices[0];
        Assert.Equal(0, choice.Index);
        Assert.NotNull(choice.Message);
        Assert.Equal("assistant", choice.Message.Role);
        Assert.NotNull(choice.Message.Content);
        Assert.NotNull(choice.FinishReason);
    }

    [Fact]
    public void Deserialize_BasicResponse_HasUsage()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("basic/response.json");

        // Act
        ChatCompletion? response = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletion);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Usage);
        Assert.True(response.Usage.PromptTokens > 0);
        Assert.True(response.Usage.CompletionTokens > 0);
        Assert.Equal(response.Usage.PromptTokens + response.Usage.CompletionTokens, response.Usage.TotalTokens);
        Assert.NotNull(response.Usage.PromptTokensDetails);
        Assert.NotNull(response.Usage.CompletionTokensDetails);
    }

    [Fact]
    public void Deserialize_SystemMessageResponse_HasContent()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("system_message/response.json");

        // Act
        ChatCompletion? response = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletion);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Choices);
        var message = response.Choices[0].Message;
        Assert.Equal("assistant", message.Role);
        Assert.NotNull(message.Content);
        Assert.Contains("Ahoy, matey", message.Content, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public void Deserialize_MultiTurnResponse_HasContent()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("multi_turn/response.json");

        // Act
        ChatCompletion? response = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletion);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Choices);
        var message = response.Choices[0].Message;
        Assert.Equal("assistant", message.Role);
        Assert.NotNull(message.Content);
    }

    [Fact]
    public void Deserialize_FunctionCallingResponse_HasToolCalls()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("function_calling/response.json");

        // Act
        ChatCompletion? response = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletion);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Choices);

        var choice = response.Choices[0];
        Assert.Equal("tool_calls", choice.FinishReason);

        var message = choice.Message;
        Assert.NotNull(message.ToolCalls);
        Assert.Single(message.ToolCalls);

        var toolCall = message.ToolCalls[0];
        Assert.NotNull(toolCall.Id);
        Assert.StartsWith("call_", toolCall.Id);
        Assert.Equal("function", toolCall.Type);
        Assert.NotNull(toolCall.Function);
        Assert.Equal("get_weather", toolCall.Function.Name);
        Assert.NotNull(toolCall.Function.Arguments);
    }

    [Fact]
    public void Deserialize_JsonModeResponse_HasStructuredOutput()
    {
        // Arrange
        string json = LoadChatCompletionsTraceFile("json_mode/response.json");

        // Act
        ChatCompletion? response = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletion);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Choices);

        var message = response.Choices[0].Message;
        Assert.NotNull(message.Content);

        // Verify the content is valid JSON
        using var jsonDoc = JsonDocument.Parse(message.Content);
        var jsonRoot = jsonDoc.RootElement;
        Assert.Equal(JsonValueKind.Object, jsonRoot.ValueKind);
        Assert.True(jsonRoot.TryGetProperty("name", out _));
        Assert.True(jsonRoot.TryGetProperty("age", out _));
        Assert.True(jsonRoot.TryGetProperty("occupation", out _));
    }

    [Fact]
    public void Deserialize_AllResponses_HaveRequiredFields()
    {
        // Arrange
        string[] responsePaths =
        [
            "basic/response.json",
            "system_message/response.json",
            "multi_turn/response.json",
            "function_calling/response.json",
            "json_mode/response.json"
        ];

        foreach (var path in responsePaths)
        {
            string json = LoadChatCompletionsTraceFile(path);

            // Act
            ChatCompletion? response = JsonSerializer.Deserialize(json, ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletion);

            // Assert
            Assert.NotNull(response);
            Assert.NotNull(response.Id);
            Assert.Equal("chat.completion", response.Object);
            Assert.True(response.Created > 0, $"Response from {path} should have created timestamp");
            Assert.NotNull(response.Model);
            Assert.NotNull(response.Choices);
            Assert.True(response.Choices.Count > 0, $"Response from {path} should have choices");
        }
    }

    [Fact]
    public void Deserialize_ResponseRoundTrip_PreservesData()
    {
        // Arrange
        string originalJson = LoadChatCompletionsTraceFile("basic/response.json");

        // Act - Deserialize and re-serialize
        ChatCompletion? response = JsonSerializer.Deserialize(originalJson, ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletion);
        string reserializedJson = JsonSerializer.Serialize(response, ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletion);
        ChatCompletion? roundtripped = JsonSerializer.Deserialize(reserializedJson, ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletion);

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(roundtripped);
        Assert.Equal(response.Id, roundtripped.Id);
        Assert.Equal(response.Created, roundtripped.Created);
        Assert.Equal(response.Model, roundtripped.Model);
        Assert.Equal(response.Choices.Count, roundtripped.Choices.Count);
    }

    #endregion

    #region Function Call Conversion Tests

    [Fact]
    public void ToChoiceMessageToolCall_NonAsciiArguments_PreservesCharacters()
    {
        // Arrange
        var functionCall = new FunctionCallContent("call_1", "get_weather", new Dictionary<string, object?> { ["location"] = "Ереван" });

        // Act
        ChoiceMessageToolCall toolCall = ChatCompletionsAgentResponseExtensions.ToChoiceMessageToolCall(functionCall);

        // Assert
        Assert.NotNull(toolCall.Function);
        Assert.Equal("""{"location":"Ереван"}""", toolCall.Function.Arguments);
    }

    #endregion

    #region Streaming Chunk Deserialization Tests

    [Fact]
    public void ParseStreamingChunks_BasicFormat_Success()
    {
        // Arrange
        string sseContent = LoadChatCompletionsTraceFile("streaming/response.txt");

        // Act
        var chunks = ParseChatCompletionChunksFromSse(sseContent);

        // Assert
        Assert.NotEmpty(chunks);
        Assert.All(chunks, chunk =>
        {
            ChatCompletionChunk? parsed = JsonSerializer.Deserialize(chunk.GetRawText(), ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletionChunk);
            Assert.NotNull(parsed);
            Assert.NotNull(parsed.Id);
            Assert.Equal("chat.completion.chunk", parsed.Object);
            Assert.True(parsed.Created > 0);
            Assert.NotNull(parsed.Model);
            Assert.NotNull(parsed.Choices);
        });
    }

    [Fact]
    public void ParseStreamingChunks_AllChunksSameId()
    {
        // Arrange
        string sseContent = LoadChatCompletionsTraceFile("streaming/response.txt");

        // Act
        var chunks = ParseChatCompletionChunksFromSse(sseContent);

        // Deserialize chunks
        var parsedChunks = chunks
            .Select(c => JsonSerializer.Deserialize(c.GetRawText(), ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletionChunk))
            .Where(c => c != null)
            .ToList();

        // Assert
        Assert.NotEmpty(parsedChunks);

        string? firstId = parsedChunks[0]!.Id;
        Assert.NotNull(firstId);
        Assert.StartsWith("chatcmpl-", firstId);

        Assert.All(parsedChunks, chunk => Assert.Equal(firstId, chunk!.Id));
    }

    [Fact]
    public void ParseStreamingChunks_FirstChunkHasRole()
    {
        // Arrange
        string sseContent = LoadChatCompletionsTraceFile("streaming/response.txt");

        // Act
        var chunks = ParseChatCompletionChunksFromSse(sseContent);
        var firstChunk = JsonSerializer.Deserialize(chunks[0].GetRawText(), ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletionChunk);

        // Assert
        Assert.NotNull(firstChunk);
        Assert.NotNull(firstChunk.Choices);
        Assert.True(firstChunk.Choices.Count > 0);

        var firstChoice = firstChunk.Choices[0];
        Assert.NotNull(firstChoice.Delta);

        if (firstChoice.Delta.Role != null)
        {
            Assert.Equal("assistant", firstChoice.Delta.Role);
        }
    }

    [Fact]
    public void ParseStreamingChunks_AccumulateContent_MatchesExpected()
    {
        // Arrange
        string sseContent = LoadChatCompletionsTraceFile("streaming/response.txt");

        // Act
        var chunks = ParseChatCompletionChunksFromSse(sseContent);
        var contentPieces = new List<string>();

        foreach (var chunkJson in chunks)
        {
            var chunk = JsonSerializer.Deserialize(chunkJson.GetRawText(), ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletionChunk);
            if (chunk?.Choices != null && chunk.Choices.Count > 0)
            {
                var delta = chunk.Choices[0].Delta;
                if (!string.IsNullOrEmpty(delta?.Content))
                {
                    contentPieces.Add(delta.Content);
                }
            }
        }

        // Assert
        Assert.NotEmpty(contentPieces);
        string fullText = string.Concat(contentPieces);
        Assert.NotEmpty(fullText);
        Assert.Contains("circuits", fullText);
        Assert.Contains("flight", fullText);
    }

    [Fact]
    public void ParseStreamingChunks_LastChunkHasFinishReason()
    {
        // Arrange
        string sseContent = LoadChatCompletionsTraceFile("streaming/response.txt");

        // Act
        var chunks = ParseChatCompletionChunksFromSse(sseContent);

        // Find chunks with finish_reason
        var chunksWithFinishReason = new List<ChatCompletionChunk>();
        foreach (var chunkJson in chunks)
        {
            var chunk = JsonSerializer.Deserialize(chunkJson.GetRawText(), ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletionChunk);
            if (chunk?.Choices != null && chunk.Choices.Count > 0 && !string.IsNullOrEmpty(chunk.Choices[0].FinishReason))
            {
                chunksWithFinishReason.Add(chunk);
            }
        }

        // Assert
        Assert.NotEmpty(chunksWithFinishReason);
        var lastChunk = chunksWithFinishReason.Last();
        Assert.Contains(lastChunk.Choices[0].FinishReason, collection: ["stop", "length", "tool_calls", "content_filter"]);
    }

    [Fact]
    public void ParseStreamingChunks_LastChunkHasUsage()
    {
        // Arrange
        string sseContent = LoadChatCompletionsTraceFile("streaming/response.txt");

        // Act
        var chunks = ParseChatCompletionChunksFromSse(sseContent);
        var lastChunkJson = chunks.Last();
        var lastChunk = JsonSerializer.Deserialize(lastChunkJson.GetRawText(), ChatCompletions.ChatCompletionsJsonContext.Default.ChatCompletionChunk);

        // Assert
        Assert.NotNull(lastChunk);
        Assert.NotNull(lastChunk.Usage);
        Assert.True(lastChunk.Usage.PromptTokens > 0);
        Assert.True(lastChunk.Usage.CompletionTokens > 0);
        Assert.Equal(lastChunk.Usage.PromptTokens + lastChunk.Usage.CompletionTokens, lastChunk.Usage.TotalTokens);
    }

    /// <summary>
    /// Helper to parse chat completion chunks from SSE response.
    /// </summary>
    private static List<JsonElement> ParseChatCompletionChunksFromSse(string sseContent)
    {
        var chunks = new List<JsonElement>();
        var lines = sseContent.Split('\n');

        for (int i = 0; i < lines.Length; i++)
        {
            var line = lines[i].TrimEnd('\r');

            if (line.StartsWith("data: ", StringComparison.Ordinal))
            {
                var jsonData = line.Substring("data: ".Length);

                // Skip [DONE] marker
                if (jsonData == "[DONE]")
                {
                    continue;
                }

                try
                {
                    var doc = JsonDocument.Parse(jsonData);
                    chunks.Add(doc.RootElement.Clone());
                }
                catch
                {
                    // Skip invalid JSON
                }
            }
        }

        return chunks;
    }

    private static string CreateRequestJson(string property, string valueJson) =>
        $$"""{"model":"gpt-4o-mini","messages":[{"role":"user","content":"Show the forecast"}],"{{property}}":{{valueJson}}}""";

    #endregion
}
