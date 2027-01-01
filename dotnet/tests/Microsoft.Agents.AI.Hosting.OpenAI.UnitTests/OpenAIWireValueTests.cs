// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Text.Json;
using Microsoft.Agents.AI.Hosting.OpenAI.ChatCompletions;
using Microsoft.Agents.AI.Hosting.OpenAI.ChatCompletions.Models;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Converters;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Models;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hosting.OpenAI.UnitTests;

/// <summary>Tests the identity and conversion contracts of OpenAI wire values.</summary>
public sealed class OpenAIWireValueTests
{
    /// <summary>An empty multipart message is replayed as an empty text message.</summary>
    [Fact]
    public void MessageContent_NormalizesEmptyMultipartInput()
    {
        // Arrange
        var typeInfo = ChatCompletionsJsonContext.Default.MessageContent;

        // Act
        var content = JsonSerializer.Deserialize("[]", typeInfo);

        // Assert
        Assert.NotNull(content);
        Assert.True(content.IsText);
        Assert.Equal(string.Empty, content.Text);
        Assert.Equal("\"\"", JsonSerializer.Serialize(content, typeInfo));
    }

    /// <summary>Invalid message content shapes are rejected instead of losing the message silently.</summary>
    [Theory]
    [InlineData("17", "Number")]
    [InlineData("""{"text":"Unexpected object"}""", "StartObject")]
    public void MessageContent_RejectsUnsupportedJsonShape(string json, string token)
    {
        // Arrange
        var typeInfo = ChatCompletionsJsonContext.Default.MessageContent;

        // Act
        var exception = Assert.Throws<JsonException>(() => JsonSerializer.Deserialize(json, typeInfo));

        // Assert
        Assert.Contains($"Unexpected token type for MessageContent: {token}", exception.Message, StringComparison.Ordinal);
    }

    /// <summary>Responses images distinguish inline data from remote URIs and keep the provider detail setting.</summary>
    [Theory]
    [InlineData("data:image/png;base64,AQI=", true, "low")]
    [InlineData("https://example.test/notebook.png", false, "high")]
    [InlineData("https://example.test/notebook.png", false, null)]
    public void ResponseImage_PreservesSourceAndDetail(string imageUrl, bool inline, string? detail)
    {
        // Arrange
        ItemContentInputImage incoming = new() { ImageUrl = imageUrl, Detail = detail };

        // Act
        var parsed = ItemContentConverter.ToAIContent(incoming);
        Assert.NotNull(parsed);
        AIContent rebuilt = inline
            ? new DataContent(Assert.IsType<DataContent>(parsed).Data, "image/png")
            : new UriContent(Assert.IsType<UriContent>(parsed).Uri, "image/png");
        rebuilt.AdditionalProperties = parsed.AdditionalProperties;
        var outgoing = Assert.IsType<ItemContentInputImage>(ItemContentConverter.ToItemContent(rebuilt));

        // Assert
        Assert.Equal(imageUrl, outgoing.ImageUrl);
        Assert.Equal(detail, outgoing.Detail);
        Assert.Null(outgoing.FileId);
        if (inline)
        {
            Assert.Equal(new byte[] { 1, 2 }, Assert.IsType<DataContent>(parsed).Data.ToArray());
        }
    }

    /// <summary>Image file references and inline file bytes retain their original wire representation.</summary>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void ResponseAttachments_RoundTripHostedImageAndInlineFile(bool hostedImage)
    {
        // Arrange
        ItemContent wire = hostedImage
            ? new ItemContentInputImage { FileId = "file_example", Detail = "high" }
            : new ItemContentInputFile { FileData = "data:;base64,AQI=", Filename = "report.bin" };

        // Act
        var content = ItemContentConverter.ToAIContent(wire);

        // Assert
        Assert.NotNull(content);
        Assert.Same(wire, ItemContentConverter.ToItemContent(content));
        if (hostedImage)
        {
            var file = Assert.IsType<HostedFileContent>(content);
            Assert.Equal("file_example", file.FileId);
            Assert.NotNull(file.AdditionalProperties);
            Assert.Equal("high", file.AdditionalProperties["detail"]);
        }
        else
        {
            var file = Assert.IsType<DataContent>(content);
            Assert.Equal(new byte[] { 1, 2 }, file.Data.ToArray());
            Assert.Equal("application/octet-stream", file.MediaType);
        }
    }

    /// <summary>A hosted file reference takes precedence over inline file bytes.</summary>
    [Fact]
    public void ResponseAttachments_PreferHostedFileIdentifierToInlineData()
    {
        // Arrange
        var wire = new ItemContentInputFile { FileId = "file_report", FileData = "data:;base64,AQI=", Filename = "report.bin" };

        // Act
        var content = ItemContentConverter.ToAIContent(wire);

        // Assert
        var file = Assert.IsType<HostedFileContent>(content);
        Assert.Equal("file_report", file.FileId);
        Assert.Same(wire, ItemContentConverter.ToItemContent(file));
    }

    /// <summary>Attachments with no usable source cannot be represented as agent content.</summary>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void ResponseAttachments_WithoutSource_CannotConvert(bool image)
    {
        // Arrange
        ItemContent wire = image
            ? new ItemContentInputImage { ImageUrl = string.Empty, FileId = string.Empty }
            : new ItemContentInputFile { FileData = string.Empty, FileId = string.Empty };

        // Act
        var content = ItemContentConverter.ToAIContent(wire);

        // Assert
        Assert.Null(content);
    }

    /// <summary>Reasoning text can be represented as output text without exposing protected data.</summary>
    [Fact]
    public void ResponseReasoningText_ExportsOnlyDisplayText()
    {
        // Arrange
        var reasoning = new TextReasoningContent("Checking availability") { ProtectedData = "opaque" };

        // Act
        var item = ItemContentConverter.ToItemContent(reasoning);

        // Assert
        var output = Assert.IsType<ItemContentOutputText>(item);
        Assert.Equal("Checking availability", output.Text);
        Assert.Empty(output.Annotations);
        Assert.Empty(output.Logprobs);
        Assert.Same(reasoning, ItemContentConverter.ToAIContent(output));
    }

    /// <summary>Replaying audio content preserves the original item and its transcript alongside audible data.</summary>
    [Fact]
    public void ResponseAudio_PreservesProviderTranscriptDuringReplay()
    {
        // Arrange
        var original = new ItemContentOutputAudio { Data = "data:;base64,AQI=", Transcript = "Meeting starts at noon." };

        // Act
        var content = ItemContentConverter.ToAIContent(original);

        // Assert
        var data = Assert.IsType<DataContent>(content);
        Assert.Equal("audio/*", data.MediaType);
        Assert.Equal(new byte[] { 1, 2 }, data.Data.ToArray());
        var replay = Assert.IsType<ItemContentOutputAudio>(ItemContentConverter.ToItemContent(data));
        Assert.Same(original, replay);
        Assert.Equal("Meeting starts at noon.", replay.Transcript);
    }

    /// <summary>Responses input keys retain their wire representation and the order of their parts.</summary>
    [Fact]
    public void InputMessageContent_UsesShapeAndOrderForEquality()
    {
        // Arrange
        var firstPart = new ItemContentInputText { Text = "First" };
        var secondPart = new ItemContentInputText { Text = "Second" };
        var combined = InputMessageContent.FromContents(firstPart, secondPart);
        var shorthand = InputMessageContent.FromText("First");
        var empty = InputMessageContent.FromContents();

        // Act
        HashSet<InputMessageContent> keys = [combined, shorthand, empty];
        keys.Add(InputMessageContent.FromContents(firstPart, secondPart));
        keys.Add(InputMessageContent.FromText("First"));
        keys.Add(InputMessageContent.FromContents());

        // Assert
        Assert.Equal(3, keys.Count);
        Assert.DoesNotContain(InputMessageContent.FromContents(secondPart, firstPart), keys);
        Assert.NotEqual(shorthand, InputMessageContent.FromContents(firstPart));
        Assert.NotEqual(combined, shorthand);
        Assert.False(combined.Equals(null));
        Assert.True(shorthand.Equals(shorthand));
        Assert.Equal("First", Assert.IsType<ItemContentInputText>(Assert.Single(shorthand.ToItemContents())).Text);
    }

    /// <summary>Additive completion usage retains provider detail counters even when a total is unknown.</summary>
    [Fact]
    public void CompletionUsage_AddsKnownCountsAndPreservesMissingTotals()
    {
        // Arrange
        var first = new CompletionUsage
        {
            CompletionTokens = 3,
            PromptTokens = 10,
            TotalTokens = 13,
            CompletionTokensDetails = new() { ReasoningTokens = 2, AcceptedPredictionTokens = 1 },
            PromptTokensDetails = new() { CachedTokens = 4 }
        };
        var second = new CompletionUsage
        {
            CompletionTokens = 7,
            PromptTokens = 15,
            CompletionTokensDetails = new() { ReasoningTokens = 4, RejectedPredictionTokens = 2 },
            PromptTokensDetails = new() { CachedTokens = 9 }
        };

        // Act
        var combined = first + second;

        // Assert
        Assert.Equal(10, combined.CompletionTokens);
        Assert.Equal(25, combined.PromptTokens);
        Assert.Null(combined.TotalTokens);
        Assert.Equal(6, combined.CompletionTokensDetails.ReasoningTokens);
        Assert.Equal(1, combined.CompletionTokensDetails.AcceptedPredictionTokens);
        Assert.Equal(2, combined.CompletionTokensDetails.RejectedPredictionTokens);
        Assert.Equal(13, combined.PromptTokensDetails.CachedTokens);
        Assert.Equal(first, CompletionUsage.Zero + first);
    }

    /// <summary>Response formats preserve their discriminator and structured-output options.</summary>
    [Theory]
    [InlineData("""{"type":"text"}""", "text")]
    [InlineData("""{"type":"json_object"}""", "json_object")]
    [InlineData("""{"type":"json_schema","json_schema":{"name":"weather","schema":{"type":"object"},"strict":true}}""", "json_schema")]
    public void ResponseFormat_RoundTripsWireOptions(string json, string kind)
    {
        // Arrange
        var typeInfo = ChatCompletionsJsonContext.Default.ResponseFormat;
        var format = Assert.IsType<ResponseFormat>(JsonSerializer.Deserialize(json, typeInfo));

        // Act
        using var wire = JsonDocument.Parse(JsonSerializer.Serialize(format, typeInfo));

        // Assert
        Assert.Equal(kind, wire.RootElement.GetProperty("type").GetString());
        Assert.Equal(kind == "text", format.IsText);
        Assert.Equal(kind == "json_object", format.IsJsonObject);
        Assert.Equal(kind == "json_schema", format.IsJsonSchema);
        if (kind == "json_schema")
        {
            var schema = wire.RootElement.GetProperty("json_schema");
            Assert.Equal("weather", schema.GetProperty("name").GetString());
            Assert.Equal("object", schema.GetProperty("schema").GetProperty("type").GetString());
            Assert.True(schema.GetProperty("strict").GetBoolean());
        }
    }

    /// <summary>Response format cache keys distinguish schemas and non-schema formats.</summary>
    [Fact]
    public void ResponseFormat_UsesSelectedFormatForEquality()
    {
        // Arrange
        using var document = JsonDocument.Parse("""{"type":"object"}""");
        var configuration = new JsonSchemaConfiguration { Name = "weather", Schema = document.RootElement };
        var schema = ResponseFormat.FromJsonSchema(new JsonSchemaResponseFormat { JsonSchema = configuration });
        var text = ResponseFormat.FromText();
        var json = ResponseFormat.FromJsonObject();
        HashSet<ResponseFormat> formats = [text, json, schema];

        // Act
        formats.Add(ResponseFormat.FromText());
        formats.Add(ResponseFormat.FromJsonObject());
        formats.Add(ResponseFormat.FromJsonSchema(new JsonSchemaResponseFormat { JsonSchema = configuration }));

        // Assert
        Assert.Equal(3, formats.Count);
        Assert.DoesNotContain(ResponseFormat.FromJsonSchema(new JsonSchemaResponseFormat { JsonSchema = configuration with { Strict = true } }), formats);
        Assert.NotEqual(text, json);
        Assert.NotEqual(json, schema);
        Assert.NotEqual(schema, text);
        Assert.False(schema.Equals(null));
        Assert.True(schema.Equals(schema));
    }

    /// <summary>Multipart chat input retains content order and is distinct from plain text.</summary>
    [Fact]
    public void MessageContent_RoundTripsOrderedParts()
    {
        // Arrange
        const string Payload = """[{"type":"text","text":"Describe this"},{"type":"image_url","image_url":{"url":"https://example.test/cloud.png","detail":"low"}}]""";
        var typeInfo = ChatCompletionsJsonContext.Default.MessageContent;
        var content = JsonSerializer.Deserialize(Payload, typeInfo);
        Assert.NotNull(content);
        Assert.NotNull(content.Contents);
        var text = MessageContent.FromText("Describe this");
        var empty = MessageContent.FromContents();

        // Act
        var restored = JsonSerializer.Deserialize(JsonSerializer.Serialize(content, typeInfo), typeInfo);
        var reversed = MessageContent.FromContents(content.Contents[1], content.Contents[0]);

        // Assert
        Assert.Collection(content.Contents,
            part => Assert.Equal("Describe this", Assert.IsType<TextContentPart>(part).Text),
            part =>
            {
                var image = Assert.IsType<ImageContentPart>(part);
                Assert.Equal("https://example.test/cloud.png", image.UrlOrData);
                Assert.Equal("low", image.ImageUrl.Detail);
            });
        Assert.Equal(content, restored);
        Assert.Contains(content, new HashSet<MessageContent> { Assert.IsType<MessageContent>(restored) });
        Assert.Contains(empty, new HashSet<MessageContent> { MessageContent.FromContents() });
        Assert.Contains(text, new HashSet<MessageContent> { MessageContent.FromText("Describe this") });
        Assert.NotEqual(content, reversed);
        Assert.NotEqual(content, empty);
        Assert.NotEqual(content, text);
        Assert.NotEqual(text, content);
        Assert.False(content.Equals(null));
        Assert.True(content.Equals(content));
    }

    /// <summary>Stop rules preserve their order and distinguish shorthand from an array.</summary>
    [Fact]
    public void StopSequences_UsesWireShapeAndOrderForEquality()
    {
        // Arrange
        var typeInfo = ChatCompletionsJsonContext.Default.StopSequences;
        var shorthand = Assert.IsType<StopSequences>(JsonSerializer.Deserialize("\"END\"", typeInfo));
        var ordered = JsonSerializer.Deserialize("""["END","STOP","PAUSE","DONE"]""", typeInfo);
        Assert.NotNull(ordered);
        StopSequences equivalent = new List<string> { "END", "STOP", "PAUSE", "DONE" };

        // Act
        HashSet<StopSequences> selections = [shorthand, ordered, equivalent, StopSequences.FromString("END")];

        // Assert
        Assert.Equal(2, selections.Count);
        Assert.Equal("END", Assert.Single(shorthand.SequenceList));
        Assert.Collection(ordered.SequenceList,
            sequence => Assert.Equal("END", sequence),
            sequence => Assert.Equal("STOP", sequence),
            sequence => Assert.Equal("PAUSE", sequence),
            sequence => Assert.Equal("DONE", sequence));
        Assert.NotEqual(shorthand, StopSequences.FromSequences(["END"]));
        Assert.NotEqual(StopSequences.FromSequences(["END"]), shorthand);
        Assert.NotEqual(ordered, StopSequences.FromSequences(["STOP", "END", "PAUSE", "DONE"]));
        Assert.False(ordered.Equals(null));
        Assert.True(ordered.Equals(ordered));
        Assert.Throws<ArgumentException>("sequences", () => StopSequences.FromSequences(["1", "2", "3", "4", "5"]));
    }

    /// <summary>Callers cannot construct a stop rule without supplying a sequence.</summary>
    [Fact]
    public void StopSequences_RejectsMissingSequences()
    {
        // Arrange
        const string? MissingSequence = null;
        IList<string>? missingSequences = null;

        // Act and assert
        Assert.Throws<ArgumentNullException>("singleSequence", () => StopSequences.FromString(MissingSequence!));
        Assert.Throws<ArgumentException>("sequences", () => StopSequences.FromSequences(missingSequences!));
        Assert.Throws<ArgumentException>("sequences", () => StopSequences.FromSequences([]));
    }

    /// <summary>Equivalent selectors deduplicate, but different tools and selector kinds remain distinct.</summary>
    [Fact]
    public void ToolChoices_PreserveSelectionInCollections()
    {
        // Arrange
        var allowed = new AllowedToolsConfiguration
        {
            Mode = "required",
            Tools = [new ToolDefinition { Type = "function", Function = new FunctionReference { Name = "forecast" } }]
        };
        ToolChoice[] first =
        [
            "required",
            ToolChoice.FromAllowedTools(new AllowedToolsChoice { AllowedTools = allowed }),
            ToolChoice.FromFunction(new FunctionToolChoice { Function = new FunctionReference { Name = "forecast" } }),
            ToolChoice.FromCustom(new CustomToolChoice { Custom = new CustomToolObject { Name = "forecast" } })
        ];
        ToolChoice[] equivalent =
        [
            "required",
            ToolChoice.FromAllowedTools(new AllowedToolsChoice { AllowedTools = allowed }),
            ToolChoice.FromFunction(new FunctionToolChoice { Function = new FunctionReference { Name = "forecast" } }),
            ToolChoice.FromCustom(new CustomToolChoice { Custom = new CustomToolObject { Name = "forecast" } })
        ];
        HashSet<ToolChoice> choices = [.. first];

        // Act
        choices.UnionWith(equivalent);

        // Assert
        Assert.Equal(first.Length, choices.Count);
        for (int i = 0; i < first.Length; i++)
        {
            Assert.True(first[i].Equals(first[i]));
            Assert.False(first[i].Equals(null));
            Assert.Equal(first[i], equivalent[i]);
            Assert.Contains(equivalent[i], choices);
            Assert.All(first, choice =>
            {
                if (!ReferenceEquals(first[i], choice))
                {
                    Assert.NotEqual(first[i], choice);
                }
            });
        }

        Assert.DoesNotContain(ToolChoice.FromFunction(new FunctionToolChoice { Function = new FunctionReference { Name = "calendar" } }), choices);
    }

    /// <summary>Input equality preserves message sequence and distinguishes the array and shorthand forms.</summary>
    [Fact]
    public void ResponseInput_PreservesWireShapeAndMessageOrder()
    {
        // Arrange
        const string Messages = """[{"role":"user","content":"Start"},{"role":"assistant","content":"Done"}]""";
        var typeInfo = OpenAIHostingJsonContext.Default.ResponseInput;
        var input = JsonSerializer.Deserialize(Messages, typeInfo);
        Assert.NotNull(input);
        var messages = input.GetInputMessages();
        var text = ResponseInput.FromText("Start");
        var empty = ResponseInput.FromMessages();

        // Act
        using var wire = JsonDocument.Parse(JsonSerializer.Serialize(input, typeInfo));
        var equivalent = ResponseInput.FromMessages(messages.ToArray());
        var reversed = ResponseInput.FromMessages(messages[1], messages[0]);

        // Assert
        Assert.Collection(wire.RootElement.EnumerateArray(),
            message =>
            {
                Assert.Equal("user", message.GetProperty("role").GetString());
                Assert.Equal("Start", message.GetProperty("content").GetString());
            },
            message =>
            {
                Assert.Equal("assistant", message.GetProperty("role").GetString());
                Assert.Equal("Done", message.GetProperty("content").GetString());
            });
        Assert.Equal(input, equivalent);
        Assert.Equal(input.GetHashCode(), equivalent.GetHashCode());
        Assert.True(input.Equals(input));
        Assert.False(input.Equals(null));
        Assert.NotEqual(input, reversed);
        Assert.NotEqual(input, text);
        Assert.NotEqual(text, input);
        Assert.Equal(text, JsonSerializer.Deserialize(JsonSerializer.Serialize(text, typeInfo), typeInfo));
        Assert.Equal(empty, JsonSerializer.Deserialize("[]", typeInfo));
        Assert.Contains(empty, new HashSet<ResponseInput> { ResponseInput.FromMessages() });
    }

    /// <summary>Unsupported input shapes are rejected instead of becoming empty conversations.</summary>
    [Theory]
    [InlineData("{}")]
    [InlineData("17")]
    public void ResponseInput_RejectsShapesOtherThanTextAndMessages(string payload)
    {
        // Arrange
        var typeInfo = OpenAIHostingJsonContext.Default.ResponseInput;

        // Act
        var exception = Assert.Throws<JsonException>(() => JsonSerializer.Deserialize(payload, typeInfo));

        // Assert
        Assert.Contains("string or an array of messages", exception.Message, StringComparison.Ordinal);
    }

    /// <summary>Multipart message content preserves the sequence and kinds of its parts on the wire.</summary>
    [Fact]
    public void InputMessageContent_RoundTripsOrderedTextAndImageParts()
    {
        // Arrange
        const string Payload = """
            [
                {"type":"input_text","text":"Describe the diagram"},
                {"type":"input_image","image_url":"https://example.com/diagram.png","detail":"low"}
            ]
            """;
        var typeInfo = OpenAIHostingJsonContext.Default.InputMessageContent;
        var content = Assert.IsType<InputMessageContent>(JsonSerializer.Deserialize(Payload, typeInfo));

        // Act
        var message = new InputMessage { Role = ChatRole.User, Content = content }.ToChatMessage();
        var wire = JsonSerializer.SerializeToElement(content, typeInfo);

        // Assert
        Assert.Collection(message.Contents,
            part => Assert.Equal("Describe the diagram", Assert.IsType<TextContent>(part).Text),
            part =>
            {
                var image = Assert.IsType<UriContent>(part);
                Assert.Equal(new Uri("https://example.com/diagram.png"), image.Uri);
                Assert.NotNull(image.AdditionalProperties);
                Assert.Equal("low", image.AdditionalProperties["detail"]);
            });
        Assert.Collection(wire.EnumerateArray(),
            part => Assert.Equal("input_text", part.GetProperty("type").GetString()),
            part =>
            {
                Assert.Equal("input_image", part.GetProperty("type").GetString());
                Assert.Equal("https://example.com/diagram.png", part.GetProperty("image_url").GetString());
            });
    }

    /// <summary>An empty content array still produces a user message with no text.</summary>
    [Fact]
    public void InputMessageContent_EmptyPartsProduceAnEmptyMessage()
    {
        // Arrange
        var typeInfo = OpenAIHostingJsonContext.Default.InputMessageContent;
        var content = Assert.IsType<InputMessageContent>(JsonSerializer.Deserialize("[]", typeInfo));

        // Act
        var message = new InputMessage { Role = ChatRole.User, Content = content }.ToChatMessage();

        // Assert
        Assert.Equal(ChatRole.User, message.Role);
        Assert.Empty(message.Text);
    }

    /// <summary>Inline image and file input preserve their decoded bytes and original wire forms.</summary>
    [Theory]
    [InlineData("""{"type":"input_image","image_url":"data:image/png;base64,AQI=","detail":"low"}""")]
    [InlineData("""{"type":"input_file","file_data":"data:application/pdf;base64,AQI=","filename":"menu.pdf"}""")]
    public void ResponseContent_MapsInlineDataWithoutLosingWireMetadata(string payload)
    {
        // Arrange
        var typeInfo = OpenAIHostingJsonContext.Default.ItemContent;
        var original = Assert.IsType<ItemContent>(JsonSerializer.Deserialize(payload, typeInfo), exactMatch: false);

        // Act
        var data = Assert.IsType<DataContent>(ItemContentConverter.ToAIContent(original));

        // Assert
        Assert.Equal(new byte[] { 1, 2 }, data.Data.ToArray());
        var restored = Assert.IsType<ItemContent>(ItemContentConverter.ToItemContent(data), exactMatch: false);
        using var expected = JsonDocument.Parse(payload);
        var wire = JsonSerializer.SerializeToElement(restored, typeInfo);
        foreach (var property in expected.RootElement.EnumerateObject())
        {
            Assert.True(JsonElement.DeepEquals(property.Value, wire.GetProperty(property.Name)), $"Unexpected {property.Name} value.");
        }
    }

    /// <summary>Image file identifiers remain hosted references rather than being parsed as URLs.</summary>
    [Fact]
    public void ResponseContent_PreservesHostedImageIdentityAndDetail()
    {
        // Arrange
        var original = new ItemContentInputImage { FileId = "file_menu", Detail = "high" };

        // Act
        var hosted = Assert.IsType<HostedFileContent>(ItemContentConverter.ToAIContent(original));

        // Assert
        Assert.Equal("file_menu", hosted.FileId);
        Assert.NotNull(hosted.AdditionalProperties);
        Assert.Equal("high", hosted.AdditionalProperties["detail"]);
        Assert.Same(original, ItemContentConverter.ToItemContent(hosted));
    }

    /// <summary>A document reference stays provider-hosted and retains its file identifier on replay.</summary>
    [Fact]
    public void ResponseContent_RoundTripsHostedDocument()
    {
        // Arrange
        const string Payload = """{"type":"input_file","file_id":"file_menu","filename":"menu.pdf"}""";
        var typeInfo = OpenAIHostingJsonContext.Default.ItemContent;
        var original = Assert.IsType<ItemContentInputFile>(JsonSerializer.Deserialize(Payload, typeInfo));

        // Act
        var content = Assert.IsType<HostedFileContent>(ItemContentConverter.ToAIContent(original));
        var replay = Assert.IsType<ItemContentInputFile>(ItemContentConverter.ToItemContent(content));

        // Assert
        Assert.Equal("file_menu", content.FileId);
        var wire = JsonSerializer.SerializeToElement(replay, typeInfo);
        Assert.Equal("input_file", wire.GetProperty("type").GetString());
        Assert.Equal("file_menu", wire.GetProperty("file_id").GetString());
        Assert.Equal("menu.pdf", wire.GetProperty("filename").GetString());
    }

    /// <summary>Content without a corresponding message part is not turned into placeholder text.</summary>
    [Fact]
    public void ResponseContent_DoesNotTreatFunctionCallsAsMessageParts()
    {
        // Arrange
        var call = new FunctionCallContent("call_forecast", "forecast");

        // Act
        var part = ItemContentConverter.ToItemContent(call);

        // Assert
        Assert.Null(part);
    }
}
