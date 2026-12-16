// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Streaming;
using Microsoft.Agents.AI.Hosting.OpenAI.Tests;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Hosting;
using Moq;

namespace Microsoft.Agents.AI.Hosting.OpenAI.UnitTests;

/// <summary>
/// Tests for the newly added content type event generators:
/// - ErrorContentEventGenerator
/// - ImageContentEventGenerator
/// - AudioContentEventGenerator
/// - HostedFileContentEventGenerator
/// - FileContentEventGenerator
/// </summary>
public sealed class ContentTypeEventGeneratorTests : ConformanceTestBase
{
    #region TextReasoningContent Tests

    [Fact]
    public async Task TextReasoningContent_GeneratesReasoningItem_SuccessAsync()
    {
        // Arrange
        const string AgentName = "reasoning-content-agent";
        const string ExpectedText = "The first 10 prime numbers are: 2, 3, 5, 7, 11, 13, 17, 19, 23, and 29. Adding these together, we get:\n\n2 + 3 + 5 + 7 + 11 + 13 + 17 + 19 + 23 + 29 = 129\n\nSo, the sum of the first 10 prime numbers is 129.";
        HttpClient client = await this.CreateTestServerAsync(AgentName, "You are a reasoning agent.", ExpectedText, (msg) =>
        [
            new TextReasoningContent(string.Empty), // Reasoning content is emitted but not included in the output text
            new TextContent(ExpectedText)
        ]);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        Assert.NotEmpty(events);

        // Verify first item is reasoning item
        var firstItemAddedEvent = events.First(e => e.GetProperty("type").GetString() == "response.output_item.added");
        var firstItem = firstItemAddedEvent.GetProperty("item");
        Assert.Equal("reasoning", firstItem.GetProperty("type").GetString());
        Assert.Equal(0, firstItemAddedEvent.GetProperty("output_index").GetInt32());

        // Verify reasoning item done
        var firstItemDoneEvent = events.First(e =>
            e.GetProperty("type").GetString() == "response.output_item.done" &&
            e.GetProperty("output_index").GetInt32() == 0);
        var firstItemDone = firstItemDoneEvent.GetProperty("item");
        Assert.Equal("reasoning", firstItemDone.GetProperty("type").GetString());

        // Verify second item is message with text
        var secondItemAddedEvent = events.First(e =>
            e.GetProperty("type").GetString() == "response.output_item.added" &&
            e.GetProperty("output_index").GetInt32() == 1);
        var secondItem = secondItemAddedEvent.GetProperty("item");
        Assert.Equal("message", secondItem.GetProperty("type").GetString());
    }

    [Fact]
    public async Task TextReasoningContent_EmitsCorrectEventSequence_SuccessAsync()
    {
        // Arrange
        const string AgentName = "reasoning-sequence-agent";
        HttpClient client = await this.CreateTestServerAsync(AgentName, "You are a reasoning agent.", "Result", (msg) =>
        [
            new TextReasoningContent("reasoning step"),
            new TextContent("Result")
        ]);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert - Verify event sequence
        List<string?> eventTypes = events.ConvertAll(e => e.GetProperty("type").GetString());

        Assert.Equal("response.created", eventTypes[0]);
        Assert.Equal("response.in_progress", eventTypes[1]);

        // First reasoning item
        int reasoningItemAdded = eventTypes.IndexOf("response.output_item.added");
        Assert.True(reasoningItemAdded >= 0);

        // Reasoning item should be done immediately after being added (no deltas)
        int reasoningItemDone = eventTypes.FindIndex(reasoningItemAdded, e => e == "response.output_item.done");
        Assert.True(reasoningItemDone > reasoningItemAdded);

        // Then message item
        int messageItemAdded = eventTypes.FindIndex(reasoningItemDone, e => e == "response.output_item.added");
        Assert.True(messageItemAdded > reasoningItemDone);
    }

    [Fact]
    public async Task TextReasoningContent_OutputIndexIncremented_SuccessAsync()
    {
        // Arrange
        const string AgentName = "reasoning-index-agent";
        HttpClient client = await this.CreateTestServerAsync(AgentName, "You are a reasoning agent.", "Answer", (msg) =>
        [
            new TextReasoningContent("thinking..."),
            new TextContent("Answer")
        ]);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert - Verify output indices
        var itemAddedEvents = events.Where(e => e.GetProperty("type").GetString() == "response.output_item.added").ToList();

        // Should have 2 items: reasoning at index 0, message at index 1
        Assert.Equal(2, itemAddedEvents.Count);
        Assert.Equal(0, itemAddedEvents[0].GetProperty("output_index").GetInt32());
        Assert.Equal(1, itemAddedEvents[1].GetProperty("output_index").GetInt32());

        // First item should be reasoning
        Assert.Equal("reasoning", itemAddedEvents[0].GetProperty("item").GetProperty("type").GetString());
        // Second item should be message
        Assert.Equal("message", itemAddedEvents[1].GetProperty("item").GetProperty("type").GetString());
    }

    #endregion
    // Streaming request JSON for OpenAI Responses API
    private const string StreamingRequestJson = @"{""model"":""gpt-4o-mini"",""input"":""test"",""stream"":true}";

    #region ErrorContent Tests

    [Fact]
    public async Task ErrorContent_GeneratesRefusalItem_SuccessAsync()
    {
        // Arrange
        const string AgentName = "error-content-agent";
        const string ErrorMessage = "I cannot assist with that request.";
        HttpClient client = await this.CreateErrorContentAgentAsync(AgentName, ErrorMessage);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        Assert.NotEmpty(events);

        // Verify item added event
        var itemAddedEvent = events.FirstOrDefault(e => e.GetProperty("type").GetString() == "response.output_item.added");
        Assert.NotEqual(JsonValueKind.Undefined, itemAddedEvent.ValueKind);

        var item = itemAddedEvent.GetProperty("item");
        Assert.Equal("message", item.GetProperty("type").GetString());

        // Verify content contains refusal
        var content = item.GetProperty("content");
        Assert.Equal(JsonValueKind.Array, content.ValueKind);

        var contentArray = content.EnumerateArray().ToList();
        Assert.NotEmpty(contentArray);

        var refusalContent = contentArray.First(c => c.GetProperty("type").GetString() == "refusal");
        Assert.NotEqual(JsonValueKind.Undefined, refusalContent.ValueKind);
        Assert.Equal(ErrorMessage, refusalContent.GetProperty("refusal").GetString());
    }

    [Fact]
    public async Task ErrorContent_EmitsCorrectEventSequence_SuccessAsync()
    {
        // Arrange
        const string AgentName = "error-sequence-agent";
        const string ErrorMessage = "Access denied.";
        HttpClient client = await this.CreateErrorContentAgentAsync(AgentName, ErrorMessage);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert - Verify event sequence
        List<string?> eventTypes = events.ConvertAll(e => e.GetProperty("type").GetString());

        Assert.Equal("response.created", eventTypes[0]);
        Assert.Equal("response.in_progress", eventTypes[1]);
        Assert.Contains("response.output_item.added", eventTypes);
        Assert.Contains("response.content_part.added", eventTypes);
        Assert.Contains("response.content_part.done", eventTypes);
        Assert.Contains("response.output_item.done", eventTypes);
        Assert.Contains("response.completed", eventTypes);

        // Verify ordering
        int itemAdded = eventTypes.IndexOf("response.output_item.added");
        int partAdded = eventTypes.IndexOf("response.content_part.added");
        int partDone = eventTypes.IndexOf("response.content_part.done");
        int itemDone = eventTypes.IndexOf("response.output_item.done");

        Assert.True(itemAdded < partAdded);
        Assert.True(partAdded < partDone);
        Assert.True(partDone < itemDone);
    }

    [Fact]
    public async Task ErrorContent_SequenceNumbersAreCorrect_SuccessAsync()
    {
        // Arrange
        const string AgentName = "error-seq-num-agent";
        HttpClient client = await this.CreateErrorContentAgentAsync(AgentName, "Error message");

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert - Sequence numbers are sequential
        List<int> sequenceNumbers = events.ConvertAll(e => e.GetProperty("sequence_number").GetInt32());
        Assert.NotEmpty(sequenceNumbers);

        for (int i = 0; i < sequenceNumbers.Count; i++)
        {
            Assert.Equal(i, sequenceNumbers[i]);
        }
    }

    #endregion

    #region ImageContent Tests

    [Fact]
    public async Task ImageContent_UriContent_GeneratesImageItem_SuccessAsync()
    {
        // Arrange
        const string AgentName = "image-uri-agent";
        const string ImageUrl = "https://example.com/image.jpg";
        HttpClient client = await this.CreateImageContentAgentAsync(AgentName, ImageUrl, isDataUri: false);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        var itemAddedEvent = events.FirstOrDefault(e => e.GetProperty("type").GetString() == "response.output_item.added");
        Assert.NotEqual(JsonValueKind.Undefined, itemAddedEvent.ValueKind);

        var content = itemAddedEvent.GetProperty("item").GetProperty("content");
        var imageContent = content.EnumerateArray().First(c => c.GetProperty("type").GetString() == "input_image");

        Assert.NotEqual(JsonValueKind.Undefined, imageContent.ValueKind);
        Assert.Equal(ImageUrl, imageContent.GetProperty("image_url").GetString());
    }

    [Fact]
    public async Task ImageContent_DataContent_GeneratesImageItem_SuccessAsync()
    {
        // Arrange
        const string AgentName = "image-data-agent";
        const string DataUri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==";
        HttpClient client = await this.CreateImageContentAgentAsync(AgentName, DataUri, isDataUri: true);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        var itemAddedEvent = events.FirstOrDefault(e => e.GetProperty("type").GetString() == "response.output_item.added");
        Assert.NotEqual(JsonValueKind.Undefined, itemAddedEvent.ValueKind);

        var content = itemAddedEvent.GetProperty("item").GetProperty("content");
        var imageContent = content.EnumerateArray().First(c => c.GetProperty("type").GetString() == "input_image");

        Assert.NotEqual(JsonValueKind.Undefined, imageContent.ValueKind);
        Assert.Equal(DataUri, imageContent.GetProperty("image_url").GetString());
    }

    [Fact]
    public async Task ImageContent_WithDetailProperty_IncludesDetail_SuccessAsync()
    {
        // Arrange
        const string AgentName = "image-detail-agent";
        const string ImageUrl = "https://example.com/image.jpg";
        const string Detail = "high";
        HttpClient client = await this.CreateImageContentWithDetailAgentAsync(AgentName, ImageUrl, Detail);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        var itemAddedEvent = events.FirstOrDefault(e => e.GetProperty("type").GetString() == "response.output_item.added");
        Assert.NotEqual(JsonValueKind.Undefined, itemAddedEvent.ValueKind);

        var content = itemAddedEvent.GetProperty("item").GetProperty("content");
        var imageContent = content.EnumerateArray().First(c => c.GetProperty("type").GetString() == "input_image");

        Assert.NotEqual(JsonValueKind.Undefined, imageContent.ValueKind);
        Assert.True(imageContent.TryGetProperty("detail", out var detailProp));
        Assert.Equal(Detail, detailProp.GetString());
    }

    [Fact]
    public async Task ImageContent_EmitsCorrectEventSequence_SuccessAsync()
    {
        // Arrange
        const string AgentName = "image-sequence-agent";
        HttpClient client = await this.CreateImageContentAgentAsync(AgentName, "https://example.com/test.png", isDataUri: false);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        List<string?> eventTypes = events.ConvertAll(e => e.GetProperty("type").GetString());

        Assert.Contains("response.output_item.added", eventTypes);
        Assert.Contains("response.content_part.added", eventTypes);
        Assert.Contains("response.content_part.done", eventTypes);
        Assert.Contains("response.output_item.done", eventTypes);
    }

    #endregion

    #region AudioContent Tests

    [Fact]
    public async Task AudioContent_Mp3Format_GeneratesAudioItem_SuccessAsync()
    {
        // Arrange
        const string AgentName = "audio-mp3-agent";
        const string AudioDataUri = "data:audio/mpeg;base64,/+MYxAAAAAAAAAAAAAAAAAAAAAAASW5mbwAAAA8AAAACAAADhAC7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7v/////////////////////////////////////////////////////////////////";
        HttpClient client = await this.CreateAudioContentAgentAsync(AgentName, AudioDataUri, "audio/mpeg");

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        var itemAddedEvent = events.FirstOrDefault(e => e.GetProperty("type").GetString() == "response.output_item.added");
        Assert.NotEqual(JsonValueKind.Undefined, itemAddedEvent.ValueKind);

        var content = itemAddedEvent.GetProperty("item").GetProperty("content");
        var audioContent = content.EnumerateArray().First(c => c.GetProperty("type").GetString() == "input_audio");

        Assert.NotEqual(JsonValueKind.Undefined, audioContent.ValueKind);
        Assert.Equal(AudioDataUri, audioContent.GetProperty("data").GetString());
        Assert.Equal("mp3", audioContent.GetProperty("format").GetString());
    }

    [Fact]
    public async Task AudioContent_WavFormat_GeneratesCorrectFormat_SuccessAsync()
    {
        // Arrange
        const string AgentName = "audio-wav-agent";
        const string AudioDataUri = "data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAAB9AAACABAAZGF0YQAAAAA=";
        HttpClient client = await this.CreateAudioContentAgentAsync(AgentName, AudioDataUri, "audio/wav");

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        var itemAddedEvent = events.FirstOrDefault(e => e.GetProperty("type").GetString() == "response.output_item.added");
        var content = itemAddedEvent.GetProperty("item").GetProperty("content");
        var audioContent = content.EnumerateArray().First(c => c.GetProperty("type").GetString() == "input_audio");

        Assert.Equal("wav", audioContent.GetProperty("format").GetString());
    }

    [Theory]
    [InlineData("audio/opus", "opus")]
    [InlineData("audio/aac", "aac")]
    [InlineData("audio/flac", "flac")]
    [InlineData("audio/pcm", "pcm16")]
    [InlineData("audio/unknown", "mp3")] // Default fallback
    public async Task AudioContent_VariousFormats_GeneratesCorrectFormat_SuccessAsync(string mediaType, string expectedFormat)
    {
        // Arrange
        const string AgentName = "audio-format-agent";
        const string AudioDataUri = "data:audio/test;base64,AQIDBA==";
        HttpClient client = await this.CreateAudioContentAgentAsync(AgentName, AudioDataUri, mediaType);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        var itemAddedEvent = events.FirstOrDefault(e => e.GetProperty("type").GetString() == "response.output_item.added");
        var content = itemAddedEvent.GetProperty("item").GetProperty("content");
        var audioContent = content.EnumerateArray().First(c => c.GetProperty("type").GetString() == "input_audio");

        Assert.Equal(expectedFormat, audioContent.GetProperty("format").GetString());
    }

    #endregion

    #region HostedFileContent Tests

    [Fact]
    public async Task HostedFileContent_GeneratesFileItem_SuccessAsync()
    {
        // Arrange
        const string AgentName = "hosted-file-agent";
        const string FileId = "file-abc123";
        HttpClient client = await this.CreateHostedFileContentAgentAsync(AgentName, FileId);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        var itemAddedEvent = events.FirstOrDefault(e => e.GetProperty("type").GetString() == "response.output_item.added");
        Assert.NotEqual(JsonValueKind.Undefined, itemAddedEvent.ValueKind);

        var content = itemAddedEvent.GetProperty("item").GetProperty("content");
        var fileContent = content.EnumerateArray().First(c => c.GetProperty("type").GetString() == "input_file");

        Assert.NotEqual(JsonValueKind.Undefined, fileContent.ValueKind);
        Assert.Equal(FileId, fileContent.GetProperty("file_id").GetString());
    }

    [Fact]
    public async Task HostedFileContent_EmitsCorrectEventSequence_SuccessAsync()
    {
        // Arrange
        const string AgentName = "hosted-file-sequence-agent";
        HttpClient client = await this.CreateHostedFileContentAgentAsync(AgentName, "file-xyz789");

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        List<string?> eventTypes = events.ConvertAll(e => e.GetProperty("type").GetString());

        Assert.Contains("response.output_item.added", eventTypes);
        Assert.Contains("response.content_part.added", eventTypes);
        Assert.Contains("response.content_part.done", eventTypes);
        Assert.Contains("response.output_item.done", eventTypes);
    }

    #endregion

    #region FileContent Tests

    /// <summary>Streaming routes attachments by media type and preserves their order in the completed response.</summary>
    [Theory]
    [InlineData("image/png", "input_image")]
    [InlineData("audio/wav", "input_audio")]
    public async Task FileContent_FollowedByMediaPreservesAttachmentTypesAsync(string mediaType, string expectedType)
    {
        // Arrange
        const string AgentName = "mixed-attachments-agent";
        const string FileData = "data:text/plain;base64,SGVsbG8=";
        string mediaData = $"data:{mediaType};base64,AQI=";
        HttpClient client = await this.CreateTestServerAsync(AgentName, "Return the attachments.", "Result", _ =>
        [
            new DataContent(FileData) { Name = "notes.txt" },
            new DataContent(mediaData),
        ]);

        // Act
        using HttpResponseMessage response = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        var events = ParseSseEvents(await response.Content.ReadAsStringAsync());

        // Assert
        response.EnsureSuccessStatusCode();
        var completed = Assert.Single(events, e => e.GetProperty("type").GetString() == "response.completed");
        var output = completed.GetProperty("response").GetProperty("output");
        Assert.Collection(output.EnumerateArray(),
            item =>
            {
                var part = Assert.Single(item.GetProperty("content").EnumerateArray());
                Assert.Equal("input_file", part.GetProperty("type").GetString());
                Assert.Equal("notes.txt", part.GetProperty("filename").GetString());
                Assert.Equal(FileData, part.GetProperty("file_data").GetString());
            },
            item => Assert.Equal(expectedType, Assert.Single(item.GetProperty("content").EnumerateArray()).GetProperty("type").GetString()));
    }

    [Fact]
    public async Task FileContent_WithDataUri_GeneratesFileItem_SuccessAsync()
    {
        // Arrange
        const string AgentName = "file-data-agent";
        const string FileDataUri = "data:application/pdf;base64,JVBERi0xLjQKJeLjz9MK";
        const string Filename = "document.pdf";
        HttpClient client = await this.CreateFileContentAgentAsync(AgentName, FileDataUri, Filename);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        var itemAddedEvent = events.FirstOrDefault(e => e.GetProperty("type").GetString() == "response.output_item.added");
        Assert.NotEqual(JsonValueKind.Undefined, itemAddedEvent.ValueKind);

        var content = itemAddedEvent.GetProperty("item").GetProperty("content");
        var fileContent = content.EnumerateArray().First(c => c.GetProperty("type").GetString() == "input_file");

        Assert.NotEqual(JsonValueKind.Undefined, fileContent.ValueKind);
        Assert.Equal(FileDataUri, fileContent.GetProperty("file_data").GetString());
        Assert.Equal(Filename, fileContent.GetProperty("filename").GetString());
    }

    [Fact]
    public async Task FileContent_WithoutFilename_GeneratesFileItemWithoutFilename_SuccessAsync()
    {
        // Arrange
        const string AgentName = "file-no-name-agent";
        const string FileDataUri = "data:application/json;base64,eyJ0ZXN0IjoidmFsdWUifQ==";
        HttpClient client = await this.CreateFileContentAgentAsync(AgentName, FileDataUri, null);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        var itemAddedEvent = events.FirstOrDefault(e => e.GetProperty("type").GetString() == "response.output_item.added");
        var content = itemAddedEvent.GetProperty("item").GetProperty("content");
        var fileContent = content.EnumerateArray().First(c => c.GetProperty("type").GetString() == "input_file");

        Assert.NotEqual(JsonValueKind.Undefined, fileContent.ValueKind);
        Assert.Equal(FileDataUri, fileContent.GetProperty("file_data").GetString());
        // filename property might be null or absent
    }

    #endregion

    #region Mixed Content Tests

    /// <summary>Image payloads remain in order when inline and linked images are followed by audio or text.</summary>
    [Fact]
    public async Task MixedContent_ImagesAndAudioKeepTheirPayloadsAsync()
    {
        // Arrange
        const string AgentName = "mixed-image-audio-agent";
        const string ImageUrl = "https://example.com/image.jpg";
        var image = new DataContent(new byte[] { 1, 2, 3 }, "image/png");
        var audio = new DataContent(new byte[] { 4, 5, 6 }, "audio/wav");
        using HttpClient client = await this.CreateTestServerAsync(AgentName, "Describe the media.", "Summary.", _ =>
        [
            new UriContent(new Uri(ImageUrl), "image/jpeg"),
            image,
            audio,
            new UriContent(new Uri(ImageUrl), "image/jpeg"),
            new UriContent(new Uri("https://example.com/notes.txt"), "text/plain"),
            new TextContent("Summary."),
        ]);

        // Act
        using HttpResponseMessage response = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        var events = ParseSseEvents(await response.Content.ReadAsStringAsync());

        // Assert
        response.EnsureSuccessStatusCode();
        var parts = events.Where(item => item.GetProperty("type").GetString() == "response.output_item.done")
            .Select(item => Assert.Single(item.GetProperty("item").GetProperty("content").EnumerateArray()));
        Assert.Collection(parts,
            part => Assert.Equal(ImageUrl, part.GetProperty("image_url").GetString()),
            part => Assert.Equal(image.Uri, part.GetProperty("image_url").GetString()),
            part => Assert.Equal(audio.Uri, part.GetProperty("data").GetString()),
            part => Assert.Equal(ImageUrl, part.GetProperty("image_url").GetString()),
            part => Assert.Equal("Summary.", part.GetProperty("text").GetString()));
    }

    [Fact]
    public async Task MixedContent_TextAndImage_GeneratesMultipleItems_SuccessAsync()
    {
        // Arrange
        const string AgentName = "mixed-text-image-agent";
        HttpClient client = await this.CreateMixedContentAgentAsync(AgentName);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        var itemAddedEvents = events.Where(e => e.GetProperty("type").GetString() == "response.output_item.added").ToList();

        // Should have at least 2 items (text and image)
        Assert.True(itemAddedEvents.Count >= 2, $"Expected at least 2 items, got {itemAddedEvents.Count}");
    }

    [Fact]
    public async Task MixedContent_ErrorAndText_GeneratesMultipleItems_SuccessAsync()
    {
        // Arrange
        const string AgentName = "mixed-error-text-agent";
        HttpClient client = await this.CreateErrorAndTextContentAgentAsync(AgentName);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        string sseContent = await httpResponse.Content.ReadAsStringAsync();
        var events = ParseSseEvents(sseContent);

        // Assert
        var itemAddedEvents = events.Where(e => e.GetProperty("type").GetString() == "response.output_item.added").ToList();

        // Should have multiple items
        Assert.True(itemAddedEvents.Count >= 2);
    }

    #endregion

    #region Helper Methods

    private static List<JsonElement> ParseSseEvents(string sseContent)
    {
        var events = new List<JsonElement>();
        var lines = sseContent.Split('\n');

        for (int i = 0; i < lines.Length; i++)
        {
            var line = lines[i].TrimEnd('\r');

            if (line.StartsWith("event: ", StringComparison.Ordinal) && i + 1 < lines.Length)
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

        return events;
    }

    private async Task<HttpClient> CreateErrorContentAgentAsync(string agentName, string errorMessage)
    {
        return await this.CreateTestServerAsync(agentName, "You are a test agent.", string.Empty, (msg) =>
            [new ErrorContent(errorMessage)]);
    }

    private async Task<HttpClient> CreateImageContentAgentAsync(string agentName, string imageUri, bool isDataUri)
    {
        return await this.CreateTestServerAsync(agentName, "You are a test agent.", string.Empty, (msg) =>
        {
            if (isDataUri)
            {
                return [new DataContent(imageUri, "image/png")];
            }

            return [new UriContent(imageUri, "image/jpeg")];
        });
    }

    private async Task<HttpClient> CreateImageContentWithDetailAgentAsync(string agentName, string imageUri, string detail)
    {
        return await this.CreateTestServerAsync(agentName, "You are a test agent.", string.Empty, (msg) =>
        {
            var uriContent = new UriContent(imageUri, "image/jpeg")
            {
                AdditionalProperties = new AdditionalPropertiesDictionary { ["detail"] = detail }
            };
            return [uriContent];
        });
    }

    private async Task<HttpClient> CreateAudioContentAgentAsync(string agentName, string audioDataUri, string mediaType)
    {
        return await this.CreateTestServerAsync(agentName, "You are a test agent.", string.Empty, (msg) =>
            [new DataContent(audioDataUri, mediaType)]);
    }

    private async Task<HttpClient> CreateHostedFileContentAgentAsync(string agentName, string fileId)
    {
        return await this.CreateTestServerAsync(agentName, "You are a test agent.", string.Empty, (msg) =>
            [new HostedFileContent(fileId)]);
    }

    private async Task<HttpClient> CreateFileContentAgentAsync(string agentName, string fileDataUri, string? filename)
    {
        // Extract media type from data URI
        string mediaType = "application/pdf"; // default
        if (fileDataUri.StartsWith("data:", StringComparison.Ordinal))
        {
            int semicolonIndex = fileDataUri.IndexOf(';');
            if (semicolonIndex > 5)
            {
                mediaType = fileDataUri.Substring(5, semicolonIndex - 5);
            }
        }
        return await this.CreateTestServerAsync(agentName, "You are a test agent.", string.Empty, (msg) =>
            [new DataContent(fileDataUri, mediaType) { Name = filename }]);
    }

    private async Task<HttpClient> CreateMixedContentAgentAsync(string agentName)
    {
        return await this.CreateTestServerAsync(agentName, "You are a test agent.", string.Empty, (msg) =>
        [
            new TextContent("Here is an image:"),
            new UriContent("https://example.com/image.png", "image/png")
        ]);
    }

    private async Task<HttpClient> CreateErrorAndTextContentAgentAsync(string agentName)
    {
        return await this.CreateTestServerAsync(agentName, "You are a test agent.", string.Empty, (msg) =>
        [
            new TextContent("I need to inform you:"),
            new ErrorContent("The requested operation is not allowed.")
        ]);
    }

    #endregion

    #region McpCallEventGenerator Tests

    [Fact]
    public async Task McpCall_PairedCallAndResult_EmitsCombinedMcpCallItemAsync()
    {
        // Arrange
        const string AgentName = "mcp-call-agent";
        HttpClient client = await this.CreateTestServerAsync(AgentName, "You are a test agent.", string.Empty, _ =>
        [
            new McpServerToolCallContent("mcp_1", "docs_search", "microsoft_learn")
            {
                Arguments = new Dictionary<string, object?> { ["query"] = "Stream" }
            },
            new McpServerToolResultContent("mcp_1")
            {
                Outputs =
                [
                    new TextContent("Part 1"),
                    new DataContent("data:text/plain;base64,QQ==", "text/plain"),
                    new UriContent("https://example.com/doc", "text/html"),
                    new CustomOutputContent("CustomPart")
                ]
            },
            new TextContent("Summary ready.")
        ]);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        List<JsonElement> events = ParseSseEvents(await httpResponse.Content.ReadAsStringAsync());

        // Assert
        JsonElement itemAdded = events.First(e => e.GetProperty("type").GetString() == "response.output_item.added");
        JsonElement mcpItem = itemAdded.GetProperty("item");
        Assert.Equal("mcp_call", mcpItem.GetProperty("type").GetString());
        Assert.Equal("mcp_1", mcpItem.GetProperty("id").GetString());
        Assert.Equal("microsoft_learn", mcpItem.GetProperty("server_label").GetString());
        Assert.Equal("docs_search", mcpItem.GetProperty("name").GetString());
        Assert.Equal("""{"query":"Stream"}""", mcpItem.GetProperty("arguments").GetString());
        Assert.Equal("Part 1\ndata:text/plain;base64,QQ==\nhttps://example.com/doc\nCustomPart", mcpItem.GetProperty("output").GetString());
        Assert.False(mcpItem.TryGetProperty("error", out _));
        Assert.Equal(0, itemAdded.GetProperty("output_index").GetInt32());

        JsonElement completedOutput = events.Last().GetProperty("response").GetProperty("output");
        Assert.Equal(2, completedOutput.GetArrayLength());
        Assert.Equal("mcp_call", completedOutput[0].GetProperty("type").GetString());
        Assert.Equal("message", completedOutput[1].GetProperty("type").GetString());
    }

    [Fact]
    public async Task McpCall_ErrorResultAndEmptyOutputs_EmitsExpectedFieldsAsync()
    {
        // Arrange
        const string AgentName = "mcp-call-error-empty-agent";
        HttpClient client = await this.CreateTestServerAsync(AgentName, "You are a test agent.", string.Empty, _ =>
        [
            new McpServerToolCallContent("mcp_err", "broken_tool", serverName: null),
            new McpServerToolResultContent("mcp_err")
            {
                Outputs = [new ErrorContent("Tool failed"), new ErrorContent(null)]
            },
            new McpServerToolCallContent("mcp_mixed_err", "partial_tool", "server_a"),
            new McpServerToolResultContent("mcp_mixed_err")
            {
                Outputs = [new TextContent("Partial result"), new ErrorContent("Timed out")]
            },
            new McpServerToolCallContent("mcp_empty", "empty_tool", "server_a"),
            new McpServerToolResultContent("mcp_empty")
            {
                Outputs = []
            }
        ]);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        List<JsonElement> events = ParseSseEvents(await httpResponse.Content.ReadAsStringAsync());

        // Assert - consecutive MCP calls receive distinct output_index values
        List<JsonElement> itemDoneEvents = events.Where(e => e.GetProperty("type").GetString() == "response.output_item.done").ToList();
        Assert.Equal(3, itemDoneEvents.Count);
        Assert.Equal(0, itemDoneEvents[0].GetProperty("output_index").GetInt32());
        Assert.Equal(1, itemDoneEvents[1].GetProperty("output_index").GetInt32());
        Assert.Equal(2, itemDoneEvents[2].GetProperty("output_index").GetInt32());

        JsonElement errorItem = itemDoneEvents[0].GetProperty("item");
        Assert.Equal("mcp_err", errorItem.GetProperty("id").GetString());
        Assert.Equal(string.Empty, errorItem.GetProperty("server_label").GetString());
        Assert.Equal("{}", errorItem.GetProperty("arguments").GetString());
        Assert.Equal("Tool failed\n", errorItem.GetProperty("error").GetString());
        Assert.False(errorItem.TryGetProperty("output", out _));

        JsonElement mixedErrorItem = itemDoneEvents[1].GetProperty("item");
        Assert.Equal("mcp_mixed_err", mixedErrorItem.GetProperty("id").GetString());
        Assert.Equal("Partial result", mixedErrorItem.GetProperty("output").GetString());
        Assert.Equal("Timed out", mixedErrorItem.GetProperty("error").GetString());

        JsonElement emptyItem = itemDoneEvents[2].GetProperty("item");
        Assert.Equal("mcp_empty", emptyItem.GetProperty("id").GetString());
        Assert.Equal(string.Empty, emptyItem.GetProperty("output").GetString());
        Assert.False(emptyItem.TryGetProperty("error", out _));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task McpCall_UnmatchedCall_FlushedAtStreamCompletionAsync(bool precedeWithText)
    {
        // Arrange
        string agentName = precedeWithText ? "mcp-unmatched-after-text" : "mcp-unmatched-only";
        HttpClient client = await this.CreateTestServerAsync(agentName, "You are a test agent.", string.Empty, _ =>
        {
            List<AIContent> contents = [];
            if (precedeWithText)
            {
                contents.Add(new TextContent("Starting tool call."));
            }

            contents.Add(new McpServerToolCallContent("mcp_pending_1", "pending_tool", "server_x"));
            contents.Add(new McpServerToolCallContent("mcp_pending_2", "pending_tool_2", "server_x"));
            return contents;
        });

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, agentName, StreamingRequestJson);
        List<JsonElement> events = ParseSseEvents(await httpResponse.Content.ReadAsStringAsync());

        // Assert
        List<JsonElement> mcpDoneEvents = events
            .Where(e => e.GetProperty("type").GetString() == "response.output_item.done"
                && e.GetProperty("item").GetProperty("type").GetString() == "mcp_call")
            .ToList();
        Assert.Equal(2, mcpDoneEvents.Count);
        Assert.Equal(precedeWithText ? 1 : 0, mcpDoneEvents[0].GetProperty("output_index").GetInt32());
        Assert.Equal(precedeWithText ? 2 : 1, mcpDoneEvents[1].GetProperty("output_index").GetInt32());
        Assert.Equal("mcp_pending_1", mcpDoneEvents[0].GetProperty("item").GetProperty("id").GetString());
        Assert.False(mcpDoneEvents[0].GetProperty("item").TryGetProperty("output", out _));
        Assert.False(mcpDoneEvents[0].GetProperty("item").TryGetProperty("error", out _));
    }

    [Fact]
    public async Task McpCall_OrphanedResult_SkippedWithoutBreakingActiveMessageAsync()
    {
        // Arrange
        const string AgentName = "mcp-orphaned-result-agent";
        HttpClient client = await this.CreateTestServerAsync(AgentName, "You are a test agent.", string.Empty, _ =>
        [
            new TextContent("Hello "),
            new McpServerToolResultContent("unknown_call_id") { Outputs = [new TextContent("orphan")] },
            new TextContent("world")
        ]);

        // Act
        HttpResponseMessage httpResponse = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        List<JsonElement> events = ParseSseEvents(await httpResponse.Content.ReadAsStringAsync());

        // Assert
        JsonElement output = events.Last().GetProperty("response").GetProperty("output");
        JsonElement messageItem = Assert.Single(output.EnumerateArray());
        Assert.Equal("message", messageItem.GetProperty("type").GetString());
        Assert.Equal("Hello world", messageItem.GetProperty("content")[0].GetProperty("text").GetString());
    }

    [Fact]
    public void McpCallEventGenerator_DirectEdgeCases_BehaveAsExpected()
    {
        // Arrange
        var generator = new McpCallEventGenerator(
            new SequenceNumber(),
            outputIndex: 0,
            OpenAIHostingJsonUtilities.DefaultOptions,
            new Dictionary<string, McpServerToolCallContent>(StringComparer.Ordinal));

        // Act & Assert
        Assert.False(generator.IsSupported(new McpServerToolResultContent("mcp_1")));
        Assert.Throws<InvalidOperationException>(() => generator.ProcessContent(new TextContent("wrong")).ToList());
        Assert.Empty(generator.ProcessContent(new McpServerToolResultContent("missing")));
        Assert.Empty(generator.Complete());

        var requestGenerator = new ToolApprovalRequestEventGenerator(
            new IdGenerator(responseId: null, conversationId: null),
            new SequenceNumber(),
            outputIndex: 0,
            OpenAIHostingJsonUtilities.DefaultOptions);
        Assert.False(requestGenerator.IsSupported(new TextContent("x")));
        Assert.Throws<InvalidOperationException>(() => requestGenerator.ProcessContent(new TextContent("wrong")).ToList());
        Assert.Empty(requestGenerator.ProcessContent(new ToolApprovalRequestContent("req-custom", new UnsupportedToolCallContent("call-custom"))));

        var responseGenerator = new ToolApprovalResponseEventGenerator(
            new IdGenerator(responseId: null, conversationId: null),
            new SequenceNumber(),
            outputIndex: 0);
        Assert.False(responseGenerator.IsSupported(new TextContent("x")));
        Assert.Throws<InvalidOperationException>(() => responseGenerator.ProcessContent(new TextContent("wrong")).ToList());
    }

    [Fact]
    public async Task McpCall_AcrossDistinctMessages_PreservesContiguousOutputIndexAsync()
    {
        // Arrange - call-only update (msg-a), result update (msg-b), text update (msg-c), unmatched call (msg-d)
        const string AgentName = "mcp-distinct-messages-agent";
        Mock<IChatClient> chatClient = new();
        chatClient
            .Setup(c => c.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions?>(),
                It.IsAny<CancellationToken>()))
            .Returns((IEnumerable<ChatMessage> _, ChatOptions? _, CancellationToken _) =>
                new ChatResponseUpdate[]
                {
                    new(ChatRole.Assistant, [new McpServerToolCallContent("mcp_cross_1", "docs_search", "microsoft_learn")])
                    {
                        MessageId = "msg-a"
                    },
                    new(ChatRole.Assistant, [new McpServerToolResultContent("mcp_cross_1") { Outputs = [new TextContent("Found docs")] }])
                    {
                        MessageId = "msg-b"
                    },
                    new(ChatRole.Assistant, [new TextContent("Here is the answer.")])
                    {
                        MessageId = "msg-c"
                    },
                    new(ChatRole.Assistant, [new McpServerToolCallContent("mcp_unmatched_d", "follow_up", "microsoft_learn")])
                    {
                        MessageId = "msg-d"
                    }
                }.ToAsyncEnumerable());

        AIAgent agent = new ChatClientAgent(chatClient.Object, name: AgentName);

        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.AddAIAgent(AgentName, (_, _) => agent);
        builder.AddOpenAIResponses();

        await using WebApplication app = builder.Build();
        app.MapOpenAIResponses(agent);
        await app.StartAsync();
        using HttpClient client = app.GetTestClient();

        // Act
        using HttpResponseMessage response = await this.SendResponsesRequestAsync(client, AgentName, StreamingRequestJson);
        List<JsonElement> events = ParseSseEvents(await response.Content.ReadAsStringAsync());

        // Assert - output_index values are contiguous 0, 1, 2 matching response.output positions
        List<JsonElement> doneEvents = events
            .Where(e => e.GetProperty("type").GetString() == "response.output_item.done")
            .ToList();
        Assert.Equal(3, doneEvents.Count);
        Assert.Equal(0, doneEvents[0].GetProperty("output_index").GetInt32());
        Assert.Equal("mcp_call", doneEvents[0].GetProperty("item").GetProperty("type").GetString());
        Assert.Equal("mcp_cross_1", doneEvents[0].GetProperty("item").GetProperty("id").GetString());

        Assert.Equal(1, doneEvents[1].GetProperty("output_index").GetInt32());
        Assert.Equal("message", doneEvents[1].GetProperty("item").GetProperty("type").GetString());

        Assert.Equal(2, doneEvents[2].GetProperty("output_index").GetInt32());
        Assert.Equal("mcp_call", doneEvents[2].GetProperty("item").GetProperty("type").GetString());
        Assert.Equal("mcp_unmatched_d", doneEvents[2].GetProperty("item").GetProperty("id").GetString());

        JsonElement completedOutput = events.Last().GetProperty("response").GetProperty("output");
        Assert.Equal(3, completedOutput.GetArrayLength());
    }

    [Fact]
    public async Task McpCall_SeedFreshAgentSessionFromStoredConversation_OmitsHistoricalApprovalsAndPreservesMcpCallAsync()
    {
        // Arrange - pre-populate conversation storage with a completed approval + MCP call transcript,
        // then run a fresh ChatClientAgent session (with default ApprovalResponseBindingChatClient).
        const string AgentName = "mcp-fresh-session-seed-agent";
        List<ChatMessage>? receivedMessages = null;
        Mock<IChatClient> chatClient = new();
        chatClient
            .Setup(c => c.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions?>(),
                It.IsAny<CancellationToken>()))
            .Returns((IEnumerable<ChatMessage> messages, ChatOptions? _, CancellationToken _) =>
            {
                receivedMessages = messages.ToList();
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, "Continued safely.")])
                    .ToChatResponseUpdates()
                    .ToAsyncEnumerable();
            });

        AIAgent agent = new ChatClientAgent(chatClient.Object, name: AgentName);

        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.AddAIAgent(AgentName, (_, _) => agent)
            .WithInMemorySessionStore(configureIsolation: o => o.DisableIsolationKeyProvider = true);
        builder.AddOpenAIResponses();
        builder.AddOpenAIConversations();

        await using WebApplication app = builder.Build();
        app.MapOpenAIConversations();
        app.MapOpenAIResponses(agent);
        await app.StartAsync();
        using HttpClient client = app.GetTestClient();

        using StringContent createConvContent = new(
            """
            {
              "items": [
                { "type": "message", "role": "user", "content": [{ "type": "input_text", "text": "Search Stream" }] },
                { "type": "mcp_approval_request", "server_label": "microsoft_learn", "name": "docs_search", "arguments": "{\"query\":\"Stream\"}" },
                { "type": "mcp_approval_response", "approval_request_id": "mcpr_1", "approve": true },
                { "type": "mcp_call", "server_label": "microsoft_learn", "name": "docs_search", "arguments": "{\"query\":\"Stream\",\"limit\":9007199254740993}", "output": "Stream docs" },
                { "type": "message", "role": "assistant", "content": [{ "type": "output_text", "text": "Stream is abstract.", "annotations": [] }] }
              ]
            }
            """,
            Encoding.UTF8,
            "application/json");
        using HttpResponseMessage convResponse = await client.PostAsync(new Uri("/v1/conversations", UriKind.Relative), createConvContent);
        convResponse.EnsureSuccessStatusCode();
        using JsonDocument convDoc = JsonDocument.Parse(await convResponse.Content.ReadAsStringAsync());
        string conversationId = convDoc.RootElement.GetProperty("id").GetString()!;

        // Act - seed fresh session from conversation items
        using StringContent followUp = new(
            $$"""{"conversation":{{JsonSerializer.Serialize(conversationId)}},"input":"Tell me more","stream":false}""",
            Encoding.UTF8,
            "application/json");
        using HttpResponseMessage response = await client.PostAsync(new Uri($"/{AgentName}/v1/responses", UriKind.Relative), followUp);

        // Assert - ApprovalResponseBindingChatClient saw no orphaned approval request and kept the MCP call + result
        Assert.True(response.IsSuccessStatusCode, await response.Content.ReadAsStringAsync());
        Assert.NotNull(receivedMessages);
        List<AIContent> allContents = receivedMessages!.SelectMany(m => m.Contents).ToList();
        Assert.DoesNotContain(allContents, c => c is ToolApprovalRequestContent);
        Assert.DoesNotContain(allContents, c => c is ToolApprovalResponseContent);

        McpServerToolCallContent replayedCall = Assert.Single(allContents.OfType<McpServerToolCallContent>());
        McpServerToolResultContent replayedResult = Assert.Single(allContents.OfType<McpServerToolResultContent>());
        Assert.Equal("docs_search", replayedCall.Name);
        Assert.Equal("microsoft_learn", replayedCall.ServerName);
        Assert.Equal(9007199254740993L, Assert.IsType<JsonElement>(replayedCall.Arguments!["limit"]).GetInt64());
        Assert.Equal("Stream docs", Assert.IsType<TextContent>(Assert.Single(replayedResult.Outputs!)).Text);
    }

    [Fact]
    public async Task McpCall_WithoutSessionStore_ReplaysMcpCallFromConversationStorageAsync()
    {
        // Arrange
        const string AgentName = "mcp-conversation-replay-agent";
        int callCount = 0;
        List<ChatMessage>? secondTurnMessages = null;
        Mock<IChatClient> chatClient = new();
        chatClient
            .Setup(c => c.GetStreamingResponseAsync(
                It.IsAny<IEnumerable<ChatMessage>>(),
                It.IsAny<ChatOptions?>(),
                It.IsAny<CancellationToken>()))
            .Returns((IEnumerable<ChatMessage> messages, ChatOptions? _, CancellationToken _) =>
            {
                if (Interlocked.Increment(ref callCount) == 1)
                {
                    return new ChatResponse([new ChatMessage(ChatRole.Assistant,
                    [
                        new McpServerToolCallContent("mcp_turn1", "docs_search", "microsoft_learn")
                        {
                            Arguments = new Dictionary<string, object?> { ["query"] = "Stream" }
                        },
                        new McpServerToolResultContent("mcp_turn1")
                        {
                            Outputs = [new TextContent("Stream docs result")]
                        },
                        new TextContent("Here is the summary.")
                    ])]).ToChatResponseUpdates().ToAsyncEnumerable();
                }

                secondTurnMessages = messages.ToList();
                return new ChatResponse([new ChatMessage(ChatRole.Assistant, "Follow-up answer.")])
                    .ToChatResponseUpdates()
                    .ToAsyncEnumerable();
            });

        AIAgent agent = new ChatClientAgent(chatClient.Object, name: AgentName);

        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.AddAIAgent(AgentName, (_, _) => agent);
        builder.AddOpenAIResponses();
        builder.AddOpenAIConversations();

        await using WebApplication app = builder.Build();
        app.MapOpenAIConversations();
        app.MapOpenAIResponses(agent);
        await app.StartAsync();
        using HttpClient client = app.GetTestClient();
        Uri responsesUri = new($"/{AgentName}/v1/responses", UriKind.Relative);

        using StringContent createConvContent = new("{}", Encoding.UTF8, "application/json");
        using HttpResponseMessage convResponse = await client.PostAsync(new Uri("/v1/conversations", UriKind.Relative), createConvContent);
        convResponse.EnsureSuccessStatusCode();
        using JsonDocument convDoc = JsonDocument.Parse(await convResponse.Content.ReadAsStringAsync());
        string conversationId = convDoc.RootElement.GetProperty("id").GetString()!;

        // Act - Turn 1 executes auto-approved MCP call, Turn 2 replays conversation history
        using StringContent turn1 = new(
            $$"""{"conversation":{{JsonSerializer.Serialize(conversationId)}},"input":"Search Stream","stream":true}""",
            Encoding.UTF8,
            "application/json");
        using HttpResponseMessage turn1Response = await client.PostAsync(responsesUri, turn1);
        turn1Response.EnsureSuccessStatusCode();

        using StringContent turn2 = new(
            $$"""{"conversation":{{JsonSerializer.Serialize(conversationId)}},"input":"Tell me more","stream":false}""",
            Encoding.UTF8,
            "application/json");
        using HttpResponseMessage turn2Response = await client.PostAsync(responsesUri, turn2);
        turn2Response.EnsureSuccessStatusCode();

        // Assert - Turn 2 received the replayed MCP call + result in the same assistant message
        Assert.NotNull(secondTurnMessages);
        ChatMessage mcpHistoryMsg = Assert.Single(secondTurnMessages!,
            m => m.Role == ChatRole.Assistant && m.Contents.OfType<McpServerToolCallContent>().Any());
        McpServerToolCallContent replayedCall = Assert.Single(mcpHistoryMsg.Contents.OfType<McpServerToolCallContent>());
        McpServerToolResultContent replayedResult = Assert.Single(mcpHistoryMsg.Contents.OfType<McpServerToolResultContent>());
        Assert.Equal("mcp_turn1", replayedCall.CallId);
        Assert.Equal("docs_search", replayedCall.Name);
        Assert.Equal("microsoft_learn", replayedCall.ServerName);
        Assert.Equal("Stream", Assert.IsType<JsonElement>(replayedCall.Arguments!["query"]).GetString());
        Assert.Equal("mcp_turn1", replayedResult.CallId);
        Assert.Equal("Stream docs result", Assert.IsType<TextContent>(Assert.Single(replayedResult.Outputs!)).Text);
    }

    private sealed class CustomOutputContent(string value) : AIContent
    {
        public override string ToString() => value;
    }

    private sealed class UnsupportedToolCallContent(string callId) : ToolCallContent(callId);

    #endregion
}
