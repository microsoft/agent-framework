// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel;
using System.ClientModel.Primitives;
using System.Collections.Generic;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Threading.Tasks;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting.Server;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using OpenAI.Responses;

namespace Microsoft.Agents.AI.Hosting.OpenAI.UnitTests;

/// <summary>
/// Integration tests that start a web server and use the OpenAI Responses SDK client to verify protocol compatibility.
/// These tests validate both streaming and non-streaming request scenarios.
/// </summary>
public sealed class OpenAIResponsesIntegrationTests : IAsyncDisposable
{
    private WebApplication? _app;
    private HttpClient? _httpClient;

    public async ValueTask DisposeAsync()
    {
        this._httpClient?.Dispose();
        if (this._app != null)
        {
            await this._app.DisposeAsync();
        }
    }

    /// <summary>
    /// Verifies that streaming responses work correctly with the OpenAI SDK client.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_WithSimpleMessage_ReturnsStreamingUpdatesAsync()
    {
        // Arrange
        const string AgentName = "streaming-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "One Two Three";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Count to 3");

        // Assert
        List<StreamingResponseUpdate> updates = [];
        StringBuilder contentBuilder = new();
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            updates.Add(update);
            if (update is StreamingResponseOutputTextDeltaUpdate textDelta)
            {
                contentBuilder.Append(textDelta.Delta);
            }
        }

        Assert.NotEmpty(updates);

        // Verify we got various streaming update types
        Assert.Contains(updates, u => u is StreamingResponseCreatedUpdate);
        Assert.Contains(updates, u => u is StreamingResponseCompletedUpdate);
        Assert.Contains(updates, u => u is StreamingResponseOutputTextDeltaUpdate);

        // Verify content was received
        string content = contentBuilder.ToString();
        Assert.Equal(ExpectedResponse, content);
    }

    /// <summary>
    /// Verifies that non-streaming responses work correctly with the OpenAI SDK client.
    /// </summary>
    [Fact]
    public async Task CreateResponse_WithSimpleMessage_ReturnsCompleteResponseAsync()
    {
        // Arrange
        const string AgentName = "non-streaming-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Hello! How can I help you today?";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        ResponseResult response = await responseClient.CreateResponseAsync("test-model", "Hello");

        // Assert
        Assert.NotNull(response);
        Assert.Equal(ResponseStatus.Completed, response.Status);
        Assert.NotNull(response.Id);

        // Verify content
        string content = response.GetOutputText();
        Assert.Equal(ExpectedResponse, content);
    }

    /// <summary>
    /// Verifies that streaming responses can handle multiple content chunks.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_WithMultipleChunks_StreamsAllContentAsync()
    {
        // Arrange
        const string AgentName = "multi-chunk-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "This is a test response with multiple words";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        List<StreamingResponseUpdate> updates = [];
        StringBuilder contentBuilder = new();
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            updates.Add(update);
            if (update is StreamingResponseOutputTextDeltaUpdate textDelta)
            {
                contentBuilder.Append(textDelta.Delta);
            }
        }

        // Verify all content was received
        string receivedContent = contentBuilder.ToString();
        Assert.Equal(ExpectedResponse, receivedContent);

        // Verify multiple content chunks were received
        List<StreamingResponseOutputTextDeltaUpdate> contentUpdates = updates.OfType<StreamingResponseOutputTextDeltaUpdate>().ToList();
        Assert.True(contentUpdates.Count > 1, "Expected multiple content chunks in streaming response");
    }

    /// <summary>
    /// Verifies that multiple agents can be accessed via the same server.
    /// </summary>
    [Fact]
    public async Task CreateResponse_WithMultipleAgents_EachAgentRespondsCorrectlyAsync()
    {
        // Arrange
        const string Agent1Name = "agent-one";
        const string Agent1Instructions = "You are agent one.";
        const string Agent1Response = "Response from agent one";

        const string Agent2Name = "agent-two";
        const string Agent2Instructions = "You are agent two.";
        const string Agent2Response = "Response from agent two";

        this._httpClient = await this.CreateTestServerWithMultipleAgentsAsync(
            (Agent1Name, Agent1Instructions, Agent1Response),
            (Agent2Name, Agent2Instructions, Agent2Response));

        ResponsesClient responseClient1 = this.CreateResponseClient(Agent1Name);
        ResponsesClient responseClient2 = this.CreateResponseClient(Agent2Name);

        // Act
        ResponseResult response1 = await responseClient1.CreateResponseAsync("test-model", "Hello");
        ResponseResult response2 = await responseClient2.CreateResponseAsync("test-model", "Hello");

        // Assert
        string content1 = response1.GetOutputText();
        string content2 = response2.GetOutputText();

        Assert.Equal(Agent1Response, content1);
        Assert.Equal(Agent2Response, content2);
        Assert.NotEqual(content1, content2);
    }

    /// <summary>
    /// Verifies that streaming and non-streaming work correctly for the same agent.
    /// </summary>
    [Fact]
    public async Task CreateResponse_SameAgentStreamingAndNonStreaming_BothWorkCorrectlyAsync()
    {
        // Arrange
        const string AgentName = "dual-mode-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "This is the response";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act - Non-streaming
        ResponseResult nonStreamingResponse = await responseClient.CreateResponseAsync("test-model", "Test");

        // Act - Streaming
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");
        StringBuilder streamingContent = new();
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            if (update is StreamingResponseOutputTextDeltaUpdate textDelta)
            {
                streamingContent.Append(textDelta.Delta);
            }
        }

        // Assert
        string nonStreamingContent = nonStreamingResponse.GetOutputText();
        Assert.Equal(ExpectedResponse, nonStreamingContent);
        Assert.Equal(ExpectedResponse, streamingContent.ToString());
    }

    /// <summary>
    /// Verifies that the response status is correctly set for completed responses.
    /// </summary>
    [Fact]
    public async Task CreateResponse_CompletedResponse_HasCorrectStatusAsync()
    {
        // Arrange
        const string AgentName = "status-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Complete";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        ResponseResult response = await responseClient.CreateResponseAsync("test-model", "Test");

        // Assert
        Assert.Equal(ResponseStatus.Completed, response.Status);
        Assert.NotNull(response.Id);
        Assert.Equal(ExpectedResponse, response.GetOutputText());
    }

    /// <summary>
    /// Verifies that streaming responses contain the expected event sequence.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_VerifyEventSequence_ContainsExpectedEventsAsync()
    {
        // Arrange
        const string AgentName = "event-sequence-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Test response with multiple words";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        List<StreamingResponseUpdate> updates = [];
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            updates.Add(update);
        }

        // Verify event sequence
        Assert.NotEmpty(updates);

        // First event should be created
        Assert.IsType<StreamingResponseCreatedUpdate>(updates[0]);

        // Last event should be completed
        StreamingResponseUpdate lastUpdate = updates[^1];
        Assert.IsType<StreamingResponseCompletedUpdate>(lastUpdate);

        // Should contain text delta events in between
        List<StreamingResponseUpdate> textDeltas = updates.Where(u => u is StreamingResponseOutputTextDeltaUpdate).ToList();
        Assert.NotEmpty(textDeltas);
    }

    /// <summary>
    /// Verifies that streaming responses properly handle empty responses.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_EmptyResponse_HandlesGracefullyAsync()
    {
        // Arrange
        const string AgentName = "empty-response-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        List<StreamingResponseUpdate> updates = [];
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            updates.Add(update);
        }

        // Should still receive created and completed events
        Assert.NotEmpty(updates);
        Assert.Contains(updates, u => u is StreamingResponseCreatedUpdate);
        Assert.Contains(updates, u => u is StreamingResponseCompletedUpdate);
    }

    /// <summary>
    /// Verifies that non-streaming responses include proper metadata.
    /// </summary>
    [Fact]
    public async Task CreateResponse_IncludesMetadata_HasRequiredFieldsAsync()
    {
        // Arrange
        const string AgentName = "metadata-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Response with metadata";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        ResponseResult response = await responseClient.CreateResponseAsync("test-model", "Test");

        // Assert
        Assert.NotNull(response.Id);
        Assert.NotNull(response.Model);
        Assert.NotEqual(default, response.CreatedAt);
        Assert.Equal(ResponseStatus.Completed, response.Status);
    }

    /// <summary>
    /// Verifies that streaming responses handle very long text correctly.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_LongText_StreamsAllContentAsync()
    {
        // Arrange
        const string AgentName = "long-text-agent";
        const string Instructions = "You are a helpful assistant.";
        string expectedResponse = string.Join(" ", Enumerable.Range(1, 100).Select(i => $"Word{i}"));

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, expectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Generate long text");

        // Assert
        StringBuilder contentBuilder = new();
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            if (update is StreamingResponseOutputTextDeltaUpdate textDelta)
            {
                contentBuilder.Append(textDelta.Delta);
            }
        }

        string receivedContent = contentBuilder.ToString();
        Assert.Equal(expectedResponse, receivedContent);
    }

    /// <summary>
    /// Verifies that streaming responses properly track output indices.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_OutputIndices_AreConsistentAsync()
    {
        // Arrange
        const string AgentName = "output-index-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Test output index";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        List<int> outputIndices = [];
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            if (update is StreamingResponseOutputItemAddedUpdate itemAdded)
            {
                outputIndices.Add(itemAdded.OutputIndex);
            }
            if (update is StreamingResponseOutputTextDeltaUpdate textDelta)
            {
                outputIndices.Add(textDelta.OutputIndex);
            }
        }

        // All output indices should be the same (first output)
        Assert.NotEmpty(outputIndices);
        Assert.All(outputIndices, index => Assert.Equal(0, index));
    }

    /// <summary>
    /// Verifies that streaming responses handle single-word responses correctly.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_SingleWord_StreamsCorrectlyAsync()
    {
        // Arrange
        const string AgentName = "single-word-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Hello";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        StringBuilder contentBuilder = new();
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            if (update is StreamingResponseOutputTextDeltaUpdate textDelta)
            {
                contentBuilder.Append(textDelta.Delta);
            }
        }

        Assert.Equal(ExpectedResponse, contentBuilder.ToString());
    }

    /// <summary>
    /// Verifies that streaming responses preserve special characters and formatting.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_SpecialCharacters_PreservesFormattingAsync()
    {
        // Arrange
        const string AgentName = "special-chars-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Hello! How are you? I'm fine. 100% great!";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        StringBuilder contentBuilder = new();
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            if (update is StreamingResponseOutputTextDeltaUpdate textDelta)
            {
                contentBuilder.Append(textDelta.Delta);
            }
        }

        Assert.Equal(ExpectedResponse, contentBuilder.ToString());
    }

    /// <summary>
    /// Verifies that non-streaming responses handle special characters correctly.
    /// </summary>
    [Fact]
    public async Task CreateResponse_SpecialCharacters_PreservesContentAsync()
    {
        // Arrange
        const string AgentName = "special-chars-nonstreaming-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Symbols: @#$%^&*() Quotes: \"Hello\" 'World' Unicode: 你好 🌍";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        ResponseResult response = await responseClient.CreateResponseAsync("test-model", "Test");

        // Assert
        string content = response.GetOutputText();
        Assert.Equal(ExpectedResponse, content);
    }

    /// <summary>
    /// Verifies that streaming responses include item IDs consistently.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_ItemIds_AreConsistentAsync()
    {
        // Arrange
        const string AgentName = "item-id-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Testing item IDs";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        List<string> itemIds = [];
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            if (update is StreamingResponseOutputItemAddedUpdate itemAdded)
            {
                itemIds.Add(itemAdded.Item.Id);
            }
            if (update is StreamingResponseOutputTextDeltaUpdate textDelta && !string.IsNullOrEmpty(textDelta.ItemId))
            {
                itemIds.Add(textDelta.ItemId);
            }
        }

        // All item IDs should be the same within a single response
        Assert.NotEmpty(itemIds);
        Assert.All(itemIds, id => Assert.Equal(itemIds[0], id));
    }

    /// <summary>
    /// Verifies that multiple sequential non-streaming requests work correctly.
    /// </summary>
    [Fact]
    public async Task CreateResponse_MultipleSequentialRequests_AllSucceedAsync()
    {
        // Arrange
        const string AgentName = "sequential-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Response";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act & Assert - Make 5 sequential requests
        for (int i = 0; i < 5; i++)
        {
            ResponseResult response = await responseClient.CreateResponseAsync("test-model", $"Request {i}");
            Assert.NotNull(response);
            Assert.Equal(ResponseStatus.Completed, response.Status);
            Assert.Equal(ExpectedResponse, response.GetOutputText());
        }
    }

    /// <summary>
    /// Verifies that multiple sequential streaming requests work correctly.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_MultipleSequentialRequests_AllStreamCorrectlyAsync()
    {
        // Arrange
        const string AgentName = "sequential-streaming-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Streaming response";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act & Assert - Make 3 sequential streaming requests
        for (int i = 0; i < 3; i++)
        {
            await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", $"Request {i}");
            StringBuilder contentBuilder = new();

            await foreach (StreamingResponseUpdate update in streamingResult)
            {
                if (update is StreamingResponseOutputTextDeltaUpdate textDelta)
                {
                    contentBuilder.Append(textDelta.Delta);
                }
            }

            Assert.Equal(ExpectedResponse, contentBuilder.ToString());
        }
    }

    /// <summary>
    /// Verifies that response IDs are unique across multiple requests.
    /// </summary>
    [Fact]
    public async Task CreateResponse_MultipleRequests_GenerateUniqueIdsAsync()
    {
        // Arrange
        const string AgentName = "unique-id-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Response";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        List<string> responseIds = [];
        for (int i = 0; i < 10; i++)
        {
            ResponseResult response = await responseClient.CreateResponseAsync("test-model", $"Request {i}");
            responseIds.Add(response.Id);
        }

        // Assert
        Assert.Equal(10, responseIds.Count);
        Assert.Equal(responseIds.Count, responseIds.Distinct().Count()); // All IDs should be unique
    }

    /// <summary>
    /// Verifies that streaming responses track sequence numbers correctly.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_SequenceNumbers_AreMonotonicallyIncreasingAsync()
    {
        // Arrange
        const string AgentName = "sequence-number-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Test sequence numbers with multiple words";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        List<int> sequenceNumbers = [];
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            sequenceNumbers.Add(update.SequenceNumber);
        }

        // Verify sequence numbers are monotonically increasing starting from 0
        Assert.NotEmpty(sequenceNumbers);
        Assert.Equal(0, sequenceNumbers[0]);
        for (int i = 1; i < sequenceNumbers.Count; i++)
        {
            Assert.True(sequenceNumbers[i] > sequenceNumbers[i - 1], $"Sequence number {sequenceNumbers[i]} should be greater than {sequenceNumbers[i - 1]}");
        }
    }

    /// <summary>
    /// Verifies that non-streaming responses have correct model information.
    /// </summary>
    [Fact]
    public async Task CreateResponse_ModelInformation_IsCorrectAsync()
    {
        // Arrange
        const string AgentName = "model-info-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Test model info";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        ResponseResult response = await responseClient.CreateResponseAsync("test-model", "Test");

        // Assert
        Assert.NotNull(response.Model);
        Assert.NotEmpty(response.Model);
    }

    /// <summary>
    /// Verifies that streaming responses properly handle responses with punctuation.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_Punctuation_PreservesContentAsync()
    {
        // Arrange
        const string AgentName = "punctuation-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Hello, world! How are you today? I'm doing well.";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        StringBuilder contentBuilder = new();
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            if (update is StreamingResponseOutputTextDeltaUpdate textDelta)
            {
                contentBuilder.Append(textDelta.Delta);
            }
        }

        Assert.Equal(ExpectedResponse, contentBuilder.ToString());
    }

    /// <summary>
    /// Verifies that non-streaming responses work with very short input.
    /// </summary>
    [Fact]
    public async Task CreateResponse_ShortInput_ReturnsValidResponseAsync()
    {
        // Arrange
        const string AgentName = "short-input-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "OK";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        ResponseResult response = await responseClient.CreateResponseAsync("test-model", "Hi");

        // Assert
        Assert.NotNull(response);
        Assert.Equal(ResponseStatus.Completed, response.Status);
        Assert.Equal(ExpectedResponse, response.GetOutputText());
    }

    /// <summary>
    /// Verifies that streaming responses contain content index information.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_ContentIndices_AreConsistentAsync()
    {
        // Arrange
        const string AgentName = "content-index-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Test content indices";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        List<int> contentIndices = [];
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            if (update is StreamingResponseOutputTextDeltaUpdate textDelta)
            {
                contentIndices.Add(textDelta.ContentIndex);
            }
        }

        // All content indices should be the same for a single text response
        Assert.NotEmpty(contentIndices);
        Assert.All(contentIndices, index => Assert.Equal(0, index));
    }

    /// <summary>
    /// Verifies that non-streaming responses handle newlines correctly.
    /// </summary>
    [Fact]
    public async Task CreateResponse_Newlines_PreservesFormattingAsync()
    {
        // Arrange
        const string AgentName = "newline-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Line 1\nLine 2\nLine 3";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        ResponseResult response = await responseClient.CreateResponseAsync("test-model", "Test");

        // Assert
        string content = response.GetOutputText();
        Assert.Equal(ExpectedResponse, content);
        Assert.Contains("\n", content);
    }

    /// <summary>
    /// Verifies that streaming responses handle newlines correctly.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_Newlines_PreservesFormattingAsync()
    {
        // Arrange
        const string AgentName = "newline-streaming-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "First line\nSecond line\nThird line";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        StringBuilder contentBuilder = new();
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            if (update is StreamingResponseOutputTextDeltaUpdate textDelta)
            {
                contentBuilder.Append(textDelta.Delta);
            }
        }

        string content = contentBuilder.ToString();
        Assert.Equal(ExpectedResponse, content);
        Assert.Contains("\n", content);
    }

    /// <summary>
    /// Verifies that responses with image content are properly handled in non-streaming mode.
    /// </summary>
    [Fact]
    public async Task CreateResponse_ImageContent_ReturnsCorrectlyAsync()
    {
        // Arrange
        const string AgentName = "image-content-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ImageUrl = "https://example.com/test-image.png";

        this._httpClient = await this.CreateTestServerWithCustomClientAsync(
            agentName: AgentName,
            instructions: Instructions,
            chatClient: new TestHelpers.ImageContentMockChatClient(ImageUrl));

        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        ResponseResult response = await responseClient.CreateResponseAsync("test-model", "Show me an image");

        // Assert
        Assert.NotNull(response);
        Assert.Equal(ResponseStatus.Completed, response.Status);
        Assert.NotNull(response.Id);
    }

    /// <summary>
    /// Verifies that responses with image content stream correctly.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_ImageContent_StreamsCorrectlyAsync()
    {
        // Arrange
        const string AgentName = "image-streaming-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ImageUrl = "https://example.com/test-image.png";

        this._httpClient = await this.CreateTestServerWithCustomClientAsync(
            agentName: AgentName,
            instructions: Instructions,
            chatClient: new TestHelpers.ImageContentMockChatClient(ImageUrl));

        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Show me an image");

        // Assert
        List<StreamingResponseUpdate> updates = [];
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            updates.Add(update);
        }

        Assert.NotEmpty(updates);
        Assert.Contains(updates, u => u is StreamingResponseCreatedUpdate);
        Assert.Contains(updates, u => u is StreamingResponseCompletedUpdate);
    }

    /// <summary>
    /// Verifies that responses with audio content are properly handled.
    /// </summary>
    [Fact]
    public async Task CreateResponse_AudioContent_ReturnsCorrectlyAsync()
    {
        // Arrange
        const string AgentName = "audio-content-agent";
        const string Instructions = "You are a helpful assistant.";
        const string AudioData = "base64_audio_data_here";
        const string Transcript = "This is the audio transcript";

        this._httpClient = await this.CreateTestServerWithCustomClientAsync(
            agentName: AgentName,
            instructions: Instructions,
            chatClient: new TestHelpers.AudioContentMockChatClient(AudioData, Transcript));

        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        ResponseResult response = await responseClient.CreateResponseAsync("test-model", "Generate audio");

        // Assert
        Assert.NotNull(response);
        Assert.Equal(ResponseStatus.Completed, response.Status);
        Assert.NotNull(response.Id);
    }

    /// <summary>
    /// Verifies that responses with audio content stream correctly.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_AudioContent_StreamsCorrectlyAsync()
    {
        // Arrange
        const string AgentName = "audio-streaming-agent";
        const string Instructions = "You are a helpful assistant.";
        const string AudioData = "base64_audio_data";
        const string Transcript = "Audio transcript";

        this._httpClient = await this.CreateTestServerWithCustomClientAsync(
            agentName: AgentName,
            instructions: Instructions,
            chatClient: new TestHelpers.AudioContentMockChatClient(AudioData, Transcript));

        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Generate audio");

        // Assert
        List<StreamingResponseUpdate> updates = [];
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            updates.Add(update);
        }

        Assert.NotEmpty(updates);
        Assert.Contains(updates, u => u is StreamingResponseCreatedUpdate);
        Assert.Contains(updates, u => u is StreamingResponseCompletedUpdate);
    }

    /// <summary>
    /// Verifies that responses with function calls are properly handled.
    /// </summary>
    [Fact]
    public async Task CreateResponse_FunctionCall_ReturnsCorrectlyAsync()
    {
        // Arrange
        const string AgentName = "function-call-agent";
        const string Instructions = "You are a helpful assistant.";
        const string FunctionName = "get_weather";
        const string Arguments = "{\"location\":\"Seattle\"}";

        this._httpClient = await this.CreateTestServerWithCustomClientAsync(
            agentName: AgentName,
            instructions: Instructions,
            chatClient: new TestHelpers.FunctionCallMockChatClient(FunctionName, Arguments));

        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        ResponseResult response = await responseClient.CreateResponseAsync("test-model", "What's the weather?");

        // Assert
        Assert.NotNull(response);
        Assert.NotNull(response.Id);
    }

    [Fact]
    public async Task CreateResponse_WithAllowedClientFunctionTool_ForwardsToolAndReturnsFunctionCallAsync()
    {
        // Arrange
        const string AgentName = "request-function-tool-agent";
        var chatClient = new TestHelpers.FunctionCallMockChatClient(
            "get_weather",
            """{"location":"Valencia, Spain","units":"celsius"}""");
#pragma warning disable MAAI001
        var mapOptions = new OpenAIResponsesMapOptions
        {
            DangerouslyAllowClientFunctionTools = true
        };
#pragma warning restore MAAI001

        this._httpClient = await this.CreateTestServerWithCustomClientAsync(
            agentName: AgentName,
            instructions: "You are a helpful assistant.",
            chatClient,
            mapOptions);

        using var content = new StringContent(
            """
            {
              "input": "What's the current weather in Valencia?",
              "tools": [
                {
                  "type": "function",
                  "name": "get_weather",
                  "description": "Retrieves current weather for the given location.",
                  "parameters": {
                    "type": "object",
                    "properties": {
                      "location": { "type": "string" },
                      "units": { "type": "string", "enum": [ "celsius", "fahrenheit" ] }
                    },
                    "required": [ "location", "units" ],
                    "additionalProperties": false
                  },
                  "strict": true
                }
              ]
            }
            """,
            Encoding.UTF8,
            "application/json");

        // Act
        using HttpResponseMessage httpResponse = await this._httpClient.PostAsync(
            new Uri($"/{AgentName}/v1/responses", UriKind.Relative),
            content);

        // Assert
        Assert.True(httpResponse.IsSuccessStatusCode, $"Response status: {httpResponse.StatusCode}");
        Assert.NotNull(chatClient.LastChatOptions);
        Assert.Null(chatClient.LastChatOptions.AllowMultipleToolCalls);
        Assert.Null(chatClient.LastChatOptions.ToolMode);
        AIFunctionDeclaration tool = Assert.IsAssignableFrom<AIFunctionDeclaration>(Assert.Single(chatClient.LastChatOptions.Tools!));
        Assert.Equal("get_weather", tool.Name);
        Assert.Equal("Retrieves current weather for the given location.", tool.Description);
        Assert.True(tool.JsonSchema.GetProperty("properties").TryGetProperty("units", out _));
        Assert.True(Assert.IsType<bool>(tool.AdditionalProperties["strict"]));

        using System.Text.Json.JsonDocument document =
            System.Text.Json.JsonDocument.Parse(await httpResponse.Content.ReadAsStringAsync());
        System.Text.Json.JsonElement output = Assert.Single(document.RootElement.GetProperty("output").EnumerateArray());
        Assert.Equal("function_call", output.GetProperty("type").GetString());
        Assert.Equal("get_weather", output.GetProperty("name").GetString());
    }

    [Fact]
    public async Task CreateResponse_WithHostedAIFunction_ForwardsAndExecutesToolAsync()
    {
        // Arrange
        const string AgentName = "hosted-function-tool-agent";
        const string FunctionName = "get_weather";
        int invocationCount = 0;
        var chatClient = new TestHelpers.FunctionToolExecutingMockChatClient(FunctionName);
        AIFunction function = AIFunctionFactory.Create(GetWeather, FunctionName);

        this._httpClient = await this.CreateTestServerWithHostedToolAsync(
            AgentName,
            chatClient,
            function);

        using var content = new StringContent(
            """{"input":"What's the weather in Valencia?"}""",
            Encoding.UTF8,
            "application/json");

        // Act
        using HttpResponseMessage response = await this._httpClient.PostAsync(
            new Uri($"/{AgentName}/v1/responses", UriKind.Relative),
            content);

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Equal(1, invocationCount);
        Assert.Equal("Sunny in Valencia", chatClient.FunctionResult);
        Assert.Contains(
            chatClient.FirstRequestOptions!.Tools!,
            tool => tool is AIFunction candidate && candidate.Name == FunctionName);

        using System.Text.Json.JsonDocument document =
            System.Text.Json.JsonDocument.Parse(await response.Content.ReadAsStringAsync());
        List<System.Text.Json.JsonElement> outputItems =
            document.RootElement.GetProperty("output").EnumerateArray().ToList();
        System.Text.Json.JsonElement messageItem = Assert.Single(outputItems);
        Assert.Equal("message", messageItem.GetProperty("type").GetString());
        Assert.Equal("The weather tool completed.", messageItem.GetProperty("content")[0].GetProperty("text").GetString());

        string GetWeather(string location)
        {
            invocationCount++;
            return $"Sunny in {location}";
        }
    }

    [Fact]
    public async Task CreateResponseStreaming_WithHostedAIFunction_OmitsServerExecutedFunctionCallAndResultAsync()
    {
        // Arrange
        const string AgentName = "hosted-function-tool-streaming-agent";
        const string FunctionName = "get_weather";
        int invocationCount = 0;
        var chatClient = new TestHelpers.FunctionToolExecutingMockChatClient(FunctionName);
        AIFunction function = AIFunctionFactory.Create(GetWeather, FunctionName);

        this._httpClient = await this.CreateTestServerWithHostedToolAsync(
            AgentName,
            chatClient,
            function);

        using var content = new StringContent(
            """{"input":"What's the weather in Valencia?","stream":true}""",
            Encoding.UTF8,
            "application/json");

        // Act
        using HttpResponseMessage response = await this._httpClient.PostAsync(
            new Uri($"/{AgentName}/v1/responses", UriKind.Relative),
            content);

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Equal(1, invocationCount);
        Assert.Equal("Sunny in Valencia", chatClient.FunctionResult);

        string ssePayload = await response.Content.ReadAsStringAsync();
        List<System.Text.Json.JsonElement> events = ssePayload
            .Split('\n', StringSplitOptions.RemoveEmptyEntries)
            .Where(line => line.StartsWith("data: ", StringComparison.Ordinal))
            .Select(line =>
            {
                using System.Text.Json.JsonDocument doc = System.Text.Json.JsonDocument.Parse(line["data: ".Length..]);
                return doc.RootElement.Clone();
            })
            .ToList();

        Assert.DoesNotContain(events, e =>
            string.Equals(e.GetProperty("type").GetString(), "response.function_call_arguments.delta", StringComparison.Ordinal) ||
            string.Equals(e.GetProperty("type").GetString(), "response.function_call_arguments.done", StringComparison.Ordinal));

        List<System.Text.Json.JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        System.Text.Json.JsonElement addedItem = Assert.Single(addedItems);
        Assert.Equal(0, addedItem.GetProperty("output_index").GetInt32());
        Assert.Equal("message", addedItem.GetProperty("item").GetProperty("type").GetString());

        System.Text.Json.JsonElement completedEvent = events.Last(
            e => string.Equals(e.GetProperty("type").GetString(), "response.completed", StringComparison.Ordinal));
        List<System.Text.Json.JsonElement> finalOutput =
            completedEvent.GetProperty("response").GetProperty("output").EnumerateArray().ToList();
        System.Text.Json.JsonElement finalMessage = Assert.Single(finalOutput);
        Assert.Equal("message", finalMessage.GetProperty("type").GetString());
        Assert.Equal("The weather tool completed.", finalMessage.GetProperty("content")[0].GetProperty("text").GetString());

        string GetWeather(string location)
        {
            invocationCount++;
            return $"Sunny in {location}";
        }
    }

    [Fact]
    public async Task CreateResponseStreaming_WithServerHandledResultBeforeCall_OmitsBothFromSseAndConversationStorageAsync()
    {
        // Arrange
        const string AgentName = "server-handled-reversed-streaming-agent";
        const string FunctionName = "get_weather";
        int invocationCount = 0;
        var chatClient = new ServerHandledReversedOrderChatClient(FunctionName);
        AIFunction function = AIFunctionFactory.Create(GetWeather, FunctionName);

        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        IAgentHostBuilder agentBuilder = builder
            .AddAIAgent(AgentName, (_, name) => new ChatClientAgent(chatClient, "You are a helpful assistant.", name, tools: [function]));
        builder.AddOpenAIResponses();
        builder.AddOpenAIConversations();

        this._app = builder.Build();
        this._app.MapOpenAIConversations();
        this._app.MapOpenAIResponses(agentBuilder);
        await this._app.StartAsync();

        TestServer testServer = this._app.Services.GetRequiredService<IServer>() as TestServer
            ?? throw new InvalidOperationException("TestServer not found");
        this._httpClient = testServer.CreateClient();

        using var createConversationContent = new StringContent("{}", Encoding.UTF8, "application/json");
        using HttpResponseMessage conversationResponse = await this._httpClient.PostAsync(
            new Uri("/v1/conversations", UriKind.Relative),
            createConversationContent);
        conversationResponse.EnsureSuccessStatusCode();
        using System.Text.Json.JsonDocument conversationDoc =
            System.Text.Json.JsonDocument.Parse(await conversationResponse.Content.ReadAsStringAsync());
        string conversationId = conversationDoc.RootElement.GetProperty("id").GetString()!;

        using var content = new StringContent(
            $$"""{"input":"What's the weather in Valencia?","stream":true,"conversation":"{{conversationId}}"}""",
            Encoding.UTF8,
            "application/json");

        // Act
        using HttpResponseMessage response = await this._httpClient.PostAsync(
            new Uri($"/{AgentName}/v1/responses", UriKind.Relative),
            content);

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Equal(0, invocationCount);

        string ssePayload = await response.Content.ReadAsStringAsync();
        Assert.DoesNotContain("function_call_output", ssePayload, StringComparison.Ordinal);
        Assert.DoesNotContain("secret_server_result", ssePayload, StringComparison.Ordinal);

        List<System.Text.Json.JsonElement> events = ssePayload
            .Split('\n', StringSplitOptions.RemoveEmptyEntries)
            .Where(line => line.StartsWith("data: ", StringComparison.Ordinal))
            .Select(line =>
            {
                using System.Text.Json.JsonDocument doc = System.Text.Json.JsonDocument.Parse(line["data: ".Length..]);
                return doc.RootElement.Clone();
            })
            .ToList();

        List<System.Text.Json.JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        System.Text.Json.JsonElement addedItem = Assert.Single(addedItems);
        Assert.Equal(0, addedItem.GetProperty("output_index").GetInt32());
        Assert.Equal("message", addedItem.GetProperty("item").GetProperty("type").GetString());

        using HttpResponseMessage itemsResponse = await this._httpClient.GetAsync(
            new Uri($"/v1/conversations/{conversationId}/items", UriKind.Relative));
        itemsResponse.EnsureSuccessStatusCode();
        string conversationItemsPayload = await itemsResponse.Content.ReadAsStringAsync();
        Assert.DoesNotContain("function_call_output", conversationItemsPayload, StringComparison.Ordinal);
        Assert.DoesNotContain("secret_server_result", conversationItemsPayload, StringComparison.Ordinal);

        string GetWeather(string location)
        {
            invocationCount++;
            return $"Sunny in {location}";
        }
    }

    [Fact]
    public async Task CreateResponseStreaming_WithHostedAIFunctionAndEmptyCallId_OmitsCallResultAndExceptionAsync()
    {
        // Arrange
        const string AgentName = "hosted-empty-callid-streaming-agent";
        const string FunctionName = "get_weather";
        int invocationCount = 0;
        var chatClient = new EmptyCallIdFunctionToolChatClient(FunctionName);
        AIFunction function = AIFunctionFactory.Create(GetWeather, FunctionName);

        this._httpClient = await this.CreateTestServerWithHostedToolAsync(
            AgentName,
            chatClient,
            function);

        using var content = new StringContent(
            """{"input":"What's the weather in Valencia?","stream":true}""",
            Encoding.UTF8,
            "application/json");

        // Act
        using HttpResponseMessage response = await this._httpClient.PostAsync(
            new Uri($"/{AgentName}/v1/responses", UriKind.Relative),
            content);

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Equal(1, invocationCount);

        string ssePayload = await response.Content.ReadAsStringAsync();
        Assert.DoesNotContain("function_call_output", ssePayload, StringComparison.Ordinal);
        Assert.DoesNotContain("secret backend failure", ssePayload, StringComparison.Ordinal);

        List<System.Text.Json.JsonElement> events = ssePayload
            .Split('\n', StringSplitOptions.RemoveEmptyEntries)
            .Where(line => line.StartsWith("data: ", StringComparison.Ordinal))
            .Select(line =>
            {
                using System.Text.Json.JsonDocument doc = System.Text.Json.JsonDocument.Parse(line["data: ".Length..]);
                return doc.RootElement.Clone();
            })
            .ToList();

        List<System.Text.Json.JsonElement> addedItems = events
            .Where(e => string.Equals(e.GetProperty("type").GetString(), "response.output_item.added", StringComparison.Ordinal))
            .ToList();
        System.Text.Json.JsonElement addedItem = Assert.Single(addedItems);
        Assert.Equal(0, addedItem.GetProperty("output_index").GetInt32());
        Assert.Equal("message", addedItem.GetProperty("item").GetProperty("type").GetString());

        System.Text.Json.JsonElement completedEvent = events.Last(
            e => string.Equals(e.GetProperty("type").GetString(), "response.completed", StringComparison.Ordinal));
        List<System.Text.Json.JsonElement> finalOutput =
            completedEvent.GetProperty("response").GetProperty("output").EnumerateArray().ToList();
        System.Text.Json.JsonElement finalMessage = Assert.Single(finalOutput);
        Assert.Equal("Handled gracefully.", finalMessage.GetProperty("content")[0].GetProperty("text").GetString());

        string GetWeather(string location)
        {
            invocationCount++;
            throw new InvalidOperationException("secret backend failure");
        }
    }

    private sealed class ServerHandledReversedOrderChatClient(string functionName) : IChatClient
    {
        public ChatClientMetadata Metadata { get; } = new("Test", new Uri("https://test.example.com"), "test-model");

        public Task<ChatResponse> GetResponseAsync(
            IEnumerable<ChatMessage> messages,
            ChatOptions? options = null,
            System.Threading.CancellationToken cancellationToken = default) =>
            throw new NotSupportedException();

        public async IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(
            IEnumerable<ChatMessage> messages,
            ChatOptions? options = null,
            [System.Runtime.CompilerServices.EnumeratorCancellation] System.Threading.CancellationToken cancellationToken = default)
        {
            await Task.Yield();
            yield return new ChatResponseUpdate(ChatRole.Tool, [new FunctionResultContent("call_srv", "secret_server_result")])
            {
                MessageId = "msg_1"
            };
            yield return new ChatResponseUpdate(
                ChatRole.Assistant,
                [new FunctionCallContent("call_srv", functionName, new Dictionary<string, object?> { ["location"] = "Valencia" })])
            {
                MessageId = "msg_2"
            };
            yield return new ChatResponseUpdate(ChatRole.Assistant, [new TextContent("Sunny!")])
            {
                MessageId = "msg_3"
            };
        }

        public object? GetService(Type serviceType, object? serviceKey = null) =>
            serviceType.IsInstanceOfType(this) ? this : null;

        public void Dispose()
        {
        }
    }

    private sealed class EmptyCallIdFunctionToolChatClient(string functionName) : IChatClient
    {
        private bool _functionRequested;

        public ChatClientMetadata Metadata { get; } = new("Test", new Uri("https://test.example.com"), "test-model");

        public Task<ChatResponse> GetResponseAsync(
            IEnumerable<ChatMessage> messages,
            ChatOptions? options = null,
            System.Threading.CancellationToken cancellationToken = default) =>
            throw new NotSupportedException();

        public async IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(
            IEnumerable<ChatMessage> messages,
            ChatOptions? options = null,
            [System.Runtime.CompilerServices.EnumeratorCancellation] System.Threading.CancellationToken cancellationToken = default)
        {
            await Task.Yield();
            if (!this._functionRequested)
            {
                this._functionRequested = true;
                yield return new ChatResponseUpdate(
                    ChatRole.Assistant,
                    [new FunctionCallContent(string.Empty, functionName, new Dictionary<string, object?> { ["location"] = "Valencia" })])
                {
                    MessageId = "msg_1"
                };
                yield break;
            }

            yield return new ChatResponseUpdate(ChatRole.Assistant, [new TextContent("Handled gracefully.")])
            {
                MessageId = "msg_2"
            };
        }

        public object? GetService(Type serviceType, object? serviceKey = null) =>
            serviceType.IsInstanceOfType(this) ? this : null;

        public void Dispose()
        {
        }
    }

    [Fact]
    public async Task CreateResponse_WithHostedMcpTool_ForwardsToolToResponsesProviderAsync()
    {
        // Arrange
        var chatClient = new TestHelpers.SimpleMockChatClient("Documentation found.");
#pragma warning disable MEAI001
        var hostedMcpTool = new HostedMcpServerTool(
            serverName: "test_mcp",
            serverAddress: "https://example.test/mcp")
        {
            ApprovalMode = HostedMcpServerToolApprovalMode.NeverRequire
        };
#pragma warning restore MEAI001
        const string AgentName = "hosted-mcp-tool-agent";

        this._httpClient = await this.CreateTestServerWithHostedToolAsync(
            AgentName,
            chatClient,
            hostedMcpTool);

        using var content = new StringContent(
            """{"input":"Search the documentation."}""",
            Encoding.UTF8,
            "application/json");

        // Act
        using HttpResponseMessage response = await this._httpClient.PostAsync(
            new Uri($"/{AgentName}/v1/responses", UriKind.Relative),
            content);

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        HostedMcpServerTool forwardedTool =
            Assert.IsType<HostedMcpServerTool>(Assert.Single(chatClient.LastChatOptions!.Tools!));
        Assert.Equal("test_mcp", forwardedTool.ServerName);
        Assert.Equal("https://example.test/mcp", forwardedTool.ServerAddress);
    }

    [Fact]
    public async Task CreateResponse_WithClientFunctionNamedMcp_DoesNotReplaceHostedMcpToolAsync()
    {
        // Arrange
        const string AgentName = "client-function-and-hosted-mcp-agent";
        var chatClient = new TestHelpers.SimpleMockChatClient("Documentation found.");
#pragma warning disable MEAI001
        var hostedMcpTool = new HostedMcpServerTool(
            serverName: "test_mcp",
            serverAddress: "https://example.test/mcp")
        {
            ApprovalMode = HostedMcpServerToolApprovalMode.NeverRequire
        };
#pragma warning restore MEAI001
#pragma warning disable MAAI001
        var mapOptions = new OpenAIResponsesMapOptions
        {
            DangerouslyAllowClientFunctionTools = true
        };
#pragma warning restore MAAI001

        this._httpClient = await this.CreateTestServerWithHostedToolAsync(
            AgentName,
            chatClient,
            hostedMcpTool,
            mapOptions);
        using StringContent content = CreateClientFunctionRequest("mcp");

        // Act
        using HttpResponseMessage response = await this._httpClient.PostAsync(
            new Uri($"/{AgentName}/v1/responses", UriKind.Relative),
            content);

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Contains(chatClient.LastChatOptions!.Tools!, tool => tool is HostedMcpServerTool);
        Assert.Contains(chatClient.LastChatOptions.Tools!, tool =>
            tool is AIFunctionDeclaration function && function.Name == "mcp");
    }

    [Fact]
    public async Task CreateResponse_WithConflictingClientFunction_ForwardsBothToolsToChatClientAsync()
    {
        // Arrange
        const string AgentName = "client-function-conflict-agent";
        const string FunctionName = "get_weather";
        int invocationCount = 0;
        var chatClient = new TestHelpers.FunctionCallMockChatClient(
            FunctionName,
            """{"location":"Valencia"}""");
        AIFunction hostedFunction = AIFunctionFactory.Create(GetWeather, FunctionName);
#pragma warning disable MAAI001
        var mapOptions = new OpenAIResponsesMapOptions
        {
            DangerouslyAllowClientFunctionTools = true
        };
#pragma warning restore MAAI001

        this._httpClient = await this.CreateTestServerWithHostedToolAsync(
            AgentName,
            chatClient,
            hostedFunction,
            mapOptions);
        using StringContent content = CreateClientFunctionRequest(FunctionName);

        // Act
        using HttpResponseMessage response = await this._httpClient.PostAsync(
            new Uri($"/{AgentName}/v1/responses", UriKind.Relative),
            content);

        // Assert
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Equal(0, invocationCount);
        Assert.Equal(2, chatClient.LastChatOptions!.Tools!.Count);
        Assert.Contains(hostedFunction, chatClient.LastChatOptions.Tools);
        AIFunctionDeclaration forwardedFunction =
            Assert.IsAssignableFrom<AIFunctionDeclaration>(Assert.Single(
                chatClient.LastChatOptions.Tools, tool => tool is not AIFunction));
        Assert.Equal("Client-provided function.", forwardedFunction.Description);
        Assert.Contains(
            "\"type\":\"function_call\"",
            await response.Content.ReadAsStringAsync(),
            StringComparison.Ordinal);

        string GetWeather(string location)
        {
            invocationCount++;
            return $"Sunny in {location}";
        }
    }

    /// <summary>
    /// Verifies that responses with function calls stream correctly.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_FunctionCall_StreamsCorrectlyAsync()
    {
        // Arrange
        const string AgentName = "function-call-streaming-agent";
        const string Instructions = "You are a helpful assistant.";
        const string FunctionName = "calculate";
        const string Arguments = "{\"expression\":\"2+2\"}";

        this._httpClient = await this.CreateTestServerWithCustomClientAsync(
            agentName: AgentName,
            instructions: Instructions,
            chatClient: new TestHelpers.FunctionCallMockChatClient(FunctionName, Arguments));

        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Calculate 2+2");

        // Assert
        List<StreamingResponseUpdate> updates = [];
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            updates.Add(update);
        }

        Assert.NotEmpty(updates);
        Assert.Contains(updates, u => u is StreamingResponseCreatedUpdate);
    }

    /// <summary>
    /// Verifies that responses with mixed content types are properly handled.
    /// </summary>
    [Fact]
    public async Task CreateResponse_MixedContent_ReturnsCorrectlyAsync()
    {
        // Arrange
        const string AgentName = "mixed-content-agent";
        const string Instructions = "You are a helpful assistant.";

        this._httpClient = await this.CreateTestServerWithCustomClientAsync(
            agentName: AgentName,
            instructions: Instructions,
            chatClient: new TestHelpers.MixedContentMockChatClient());

        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        ResponseResult response = await responseClient.CreateResponseAsync("test-model", "Show me various content");

        // Assert
        Assert.NotNull(response);
        Assert.Equal(ResponseStatus.Completed, response.Status);
        Assert.NotNull(response.Id);
    }

    /// <summary>
    /// Verifies that responses with mixed content types stream correctly.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_MixedContent_StreamsCorrectlyAsync()
    {
        // Arrange
        const string AgentName = "mixed-streaming-agent";
        const string Instructions = "You are a helpful assistant.";

        this._httpClient = await this.CreateTestServerWithCustomClientAsync(
            agentName: AgentName,
            instructions: Instructions,
            chatClient: new TestHelpers.MixedContentMockChatClient());

        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Show me various content");

        // Assert
        List<StreamingResponseUpdate> updates = [];
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            updates.Add(update);
        }

        Assert.NotEmpty(updates);
        Assert.Contains(updates, u => u is StreamingResponseCreatedUpdate);
        Assert.Contains(updates, u => u is StreamingResponseCompletedUpdate);

        // Should have multiple output item added events due to different content types
        List<StreamingResponseUpdate> itemAddedUpdates = updates.Where(u => u is StreamingResponseOutputItemAddedUpdate).ToList();
        Assert.NotEmpty(itemAddedUpdates);
    }

    /// <summary>
    /// Verifies that streaming text content includes proper done events.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_TextDone_IncludesDoneEventAsync()
    {
        // Arrange
        const string AgentName = "text-done-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Complete text response";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        List<StreamingResponseUpdate> updates = [];
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            updates.Add(update);
        }

        // Should contain completed event (text done is represented by completed status)
        Assert.Contains(updates, u => u is StreamingResponseCompletedUpdate);
    }

    /// <summary>
    /// Verifies that content part added events are included in streaming responses.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_ContentPartAdded_IncludesEventAsync()
    {
        // Arrange
        const string AgentName = "content-part-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Response with content parts";

        this._httpClient = await this.CreateTestServerAsync(AgentName, Instructions, ExpectedResponse);
        ResponsesClient responseClient = this.CreateResponseClient(AgentName);

        // Act
        await using AsyncStreamingResult<StreamingResponseUpdate> streamingResult = await responseClient.CreateResponseStreamingAsync("test-model", "Test");

        // Assert
        List<StreamingResponseUpdate> updates = [];
        await foreach (StreamingResponseUpdate update in streamingResult)
        {
            updates.Add(update);
        }

        // Should contain content part added event
        Assert.Contains(updates, u => u is StreamingResponseContentPartAddedUpdate);
    }

    /// <summary>
    /// Verifies that when a client provides a conversation ID, the underlying IChatClient
    /// does NOT receive that conversation ID via ChatOptions.ConversationId.
    /// This ensures that the host's conversation management is separate from the IChatClient's
    /// conversation handling (if any).
    /// </summary>
    [Fact]
    public async Task CreateResponse_WithConversationId_DoesNotForwardConversationIdToIChatClientAsync()
    {
        // Arrange
        const string AgentName = "conversation-id-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Response";

        this._httpClient = await this.CreateTestServerWithConversationsAsync(AgentName, Instructions, ExpectedResponse);
        var mockChatClient = this.ResolveMockChatClient();

        // First, create a conversation
        var createConversationRequest = new { metadata = new { agent_id = AgentName } };
        string createConvJson = System.Text.Json.JsonSerializer.Serialize(createConversationRequest);
        using StringContent createConvContent = new(createConvJson, Encoding.UTF8, "application/json");
        HttpResponseMessage createConvResponse = await this._httpClient.PostAsync(
            new Uri("/v1/conversations", UriKind.Relative),
            createConvContent);
        Assert.True(createConvResponse.IsSuccessStatusCode, $"Create conversation failed: {createConvResponse.StatusCode}");

        string convResponseJson = await createConvResponse.Content.ReadAsStringAsync();
        using var convDoc = System.Text.Json.JsonDocument.Parse(convResponseJson);
        string conversationId = convDoc.RootElement.GetProperty("id").GetString()!;

        // Act - Send request with conversation ID using raw HTTP
        // (OpenAI SDK doesn't expose ConversationId directly on CreateResponseOptions)
        var requestBody = new
        {
            input = "Test",
            agent = new { name = AgentName },
            conversation = conversationId,
            stream = false
        };
        string requestJson = System.Text.Json.JsonSerializer.Serialize(requestBody);
        using StringContent content = new(requestJson, Encoding.UTF8, "application/json");
        HttpResponseMessage httpResponse = await this._httpClient.PostAsync(
            new Uri($"/{AgentName}/v1/responses", UriKind.Relative),
            content);

        // Assert - Response is successful
        Assert.True(httpResponse.IsSuccessStatusCode, $"Response status: {httpResponse.StatusCode}");

        // Assert - The IChatClient should have received ChatOptions, but without the ConversationId set
        Assert.NotNull(mockChatClient.LastChatOptions);
        Assert.Null(mockChatClient.LastChatOptions.ConversationId);
    }

    /// <summary>
    /// Verifies that when a client provides a conversation ID in streaming mode, the underlying
    /// IChatClient does NOT receive that conversation ID via ChatOptions.ConversationId.
    /// </summary>
    [Fact]
    public async Task CreateResponseStreaming_WithConversationId_DoesNotForwardConversationIdToIChatClientAsync()
    {
        // Arrange
        const string AgentName = "conversation-streaming-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ExpectedResponse = "Streaming response";

        this._httpClient = await this.CreateTestServerWithConversationsAsync(AgentName, Instructions, ExpectedResponse);
        var mockChatClient = this.ResolveMockChatClient();

        // First, create a conversation
        var createConversationRequest = new { metadata = new { agent_id = AgentName } };
        string createConvJson = System.Text.Json.JsonSerializer.Serialize(createConversationRequest);
        using StringContent createConvContent = new(createConvJson, Encoding.UTF8, "application/json");
        HttpResponseMessage createConvResponse = await this._httpClient.PostAsync(
            new Uri("/v1/conversations", UriKind.Relative),
            createConvContent);
        Assert.True(createConvResponse.IsSuccessStatusCode, $"Create conversation failed: {createConvResponse.StatusCode}");

        string convResponseJson = await createConvResponse.Content.ReadAsStringAsync();
        using var convDoc = System.Text.Json.JsonDocument.Parse(convResponseJson);
        string conversationId = convDoc.RootElement.GetProperty("id").GetString()!;

        // Act - Send streaming request with conversation ID using raw HTTP
        var requestBody = new
        {
            input = "Test",
            agent = new { name = AgentName },
            conversation = conversationId,
            stream = true
        };
        string requestJson = System.Text.Json.JsonSerializer.Serialize(requestBody);
        using StringContent content = new(requestJson, Encoding.UTF8, "application/json");
        HttpResponseMessage httpResponse = await this._httpClient.PostAsync(
            new Uri($"/{AgentName}/v1/responses", UriKind.Relative),
            content);

        // Assert - Response is successful and is SSE
        Assert.True(httpResponse.IsSuccessStatusCode, $"Response status: {httpResponse.StatusCode}");
        Assert.Equal("text/event-stream", httpResponse.Content.Headers.ContentType?.MediaType);

        // Consume the SSE stream to complete the request
        string sseContent = await httpResponse.Content.ReadAsStringAsync();

        // Verify streaming completed successfully by checking for response.completed event
        Assert.Contains("response.completed", sseContent);

        // Assert - The IChatClient should have received ChatOptions, but without the ConversationId set
        Assert.NotNull(mockChatClient.LastChatOptions);
        Assert.Null(mockChatClient.LastChatOptions.ConversationId);
    }

    /// <summary>
    /// Verifies that conversation history is passed to the agent on subsequent requests.
    /// This test reproduces the bug described in GitHub issue #3484.
    /// </summary>
    [Fact]
    public async Task CreateResponse_WithConversation_SecondRequestIncludesPriorMessagesAsync()
    {
        // Arrange
        const string AgentName = "memory-agent";
        const string Instructions = "You are a helpful assistant.";
        const string AgentResponse = "Nice to meet you Alice";

        var mockChatClient = new TestHelpers.ConversationMemoryMockChatClient(AgentResponse);
        this._httpClient = await this.CreateTestServerWithCustomClientAndConversationsAsync(
            AgentName, Instructions, mockChatClient);

        // Create a conversation
        string createConvJson = System.Text.Json.JsonSerializer.Serialize(
            new { metadata = new { agent_id = AgentName } });
        using StringContent createConvContent = new(createConvJson, Encoding.UTF8, "application/json");
        HttpResponseMessage createConvResponse = await this._httpClient.PostAsync(
            new Uri("/v1/conversations", UriKind.Relative), createConvContent);
        Assert.True(createConvResponse.IsSuccessStatusCode);

        string convJson = await createConvResponse.Content.ReadAsStringAsync();
        using var convDoc = System.Text.Json.JsonDocument.Parse(convJson);
        string conversationId = convDoc.RootElement.GetProperty("id").GetString()!;

        // Act - First message
        await this.SendRawResponseAsync(AgentName, "My name is Alice", conversationId, stream: false);

        // Act - Second message in same conversation
        await this.SendRawResponseAsync(AgentName, "What is my name?", conversationId, stream: false);

        // Assert
        Assert.Equal(2, mockChatClient.CallHistory.Count);

        // First call: should have 1 message (just the user input)
        Assert.Single(mockChatClient.CallHistory[0]);
        Assert.Equal(ChatRole.User, mockChatClient.CallHistory[0][0].Role);

        // Second call: should have 3 messages (prior user + prior assistant + new user)
        Assert.Equal(3, mockChatClient.CallHistory[1].Count);
        Assert.Equal(ChatRole.User, mockChatClient.CallHistory[1][0].Role);
        Assert.Equal(ChatRole.Assistant, mockChatClient.CallHistory[1][1].Role);
        Assert.Equal(ChatRole.User, mockChatClient.CallHistory[1][2].Role);
    }

    /// <summary>
    /// Verifies that creating a response against a conversation id that does not exist returns
    /// HTTP 404 with an error body matching the OpenAI Responses API (type "invalid_request_error",
    /// null code), rather than surfacing as a server error during execution. Covers both the
    /// non-streaming and streaming request forms, which OpenAI both reject with a 404 before any
    /// response is produced.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task CreateResponse_WithNonexistentConversation_ReturnsNotFoundAsync(bool stream)
    {
        // Arrange
        const string AgentName = "notfound-agent";
        const string Instructions = "You are a helpful assistant.";
        const string ConversationId = "conv_does_not_exist";

        this._httpClient = await this.CreateTestServerWithConversationsAsync(AgentName, Instructions);

        var requestBody = new
        {
            input = "Test",
            agent = new { name = AgentName },
            conversation = ConversationId,
            stream
        };
        string requestJson = System.Text.Json.JsonSerializer.Serialize(requestBody);
        using StringContent content = new(requestJson, Encoding.UTF8, "application/json");

        // Act
        HttpResponseMessage httpResponse = await this._httpClient.PostAsync(
            new Uri($"/{AgentName}/v1/responses", UriKind.Relative), content);

        // Assert - 404 with the OpenAI-shaped error body (application/json, not an SSE stream)
        Assert.Equal(HttpStatusCode.NotFound, httpResponse.StatusCode);
        Assert.Equal("application/json", httpResponse.Content.Headers.ContentType?.MediaType);

        string responseJson = await httpResponse.Content.ReadAsStringAsync();
        using var doc = System.Text.Json.JsonDocument.Parse(responseJson);
        var error = doc.RootElement.GetProperty("error");
        Assert.Equal("invalid_request_error", error.GetProperty("type").GetString());
        Assert.Equal(System.Text.Json.JsonValueKind.Null, error.GetProperty("code").ValueKind);
        Assert.Contains(ConversationId, error.GetProperty("message").GetString());
        Assert.Contains("not found", error.GetProperty("message").GetString());
    }

    private async Task<HttpResponseMessage> SendRawResponseAsync(
        string agentName, string input, string conversationId, bool stream)
    {
        var requestBody = new
        {
            input,
            agent = new { name = agentName },
            conversation = conversationId,
            stream
        };
        string json = System.Text.Json.JsonSerializer.Serialize(requestBody);
        using StringContent content = new(json, Encoding.UTF8, "application/json");
        HttpResponseMessage response = await this._httpClient!.PostAsync(
            new Uri($"/{agentName}/v1/responses", UriKind.Relative), content);
        Assert.True(response.IsSuccessStatusCode, $"Response failed: {response.StatusCode}");

        // Consume the full response body to ensure execution completes
        await response.Content.ReadAsStringAsync();
        return response;
    }

    private ResponsesClient CreateResponseClient(string agentName)
    {
        return new ResponsesClient(
            credential: new ApiKeyCredential("test-api-key"),
            options: new ResponsesClientOptions
            {
                Endpoint = new Uri(this._httpClient!.BaseAddress!, $"/{agentName}/v1/"),
                Transport = new HttpClientPipelineTransport(this._httpClient)
            });
    }

    private TestHelpers.SimpleMockChatClient ResolveMockChatClient()
    {
        ArgumentNullException.ThrowIfNull(this._app, nameof(this._app));

        var chatClient = this._app.Services.GetRequiredKeyedService<IChatClient>("chat-client");
        if (chatClient is not TestHelpers.SimpleMockChatClient mockChatClient)
        {
            throw new InvalidOperationException("Mock chat client not found or of incorrect type.");
        }

        return mockChatClient;
    }

    private async Task<HttpClient> CreateTestServerAsync(string agentName, string instructions, string responseText = "Test response")
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        IChatClient mockChatClient = new TestHelpers.SimpleMockChatClient(responseText);
        builder.Services.AddKeyedSingleton("chat-client", mockChatClient);
        builder.AddOpenAIResponses();
        builder.AddChatClientAgent(agentName, instructions, chatClientServiceKey: "chat-client");

        this._app = builder.Build();
        AIAgent agent = this._app.Services.GetRequiredKeyedService<AIAgent>(agentName);
        this._app.MapOpenAIResponses(agent);

        await this._app.StartAsync();

        TestServer testServer = this._app.Services.GetRequiredService<IServer>() as TestServer
            ?? throw new InvalidOperationException("TestServer not found");

        return testServer.CreateClient();
    }

    private async Task<HttpClient> CreateTestServerWithConversationsAsync(string agentName, string instructions, string responseText = "Test response")
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        IChatClient mockChatClient = new TestHelpers.SimpleMockChatClient(responseText);
        builder.Services.AddKeyedSingleton("chat-client", mockChatClient);
        builder.AddOpenAIResponses();
        builder.AddOpenAIConversations();
        builder.AddChatClientAgent(agentName, instructions, chatClientServiceKey: "chat-client");

        this._app = builder.Build();
        AIAgent agent = this._app.Services.GetRequiredKeyedService<AIAgent>(agentName);
        this._app.MapOpenAIResponses(agent);
        this._app.MapOpenAIConversations();

        await this._app.StartAsync();

        TestServer testServer = this._app.Services.GetRequiredService<IServer>() as TestServer
            ?? throw new InvalidOperationException("TestServer not found");

        return testServer.CreateClient();
    }

    private async Task<HttpClient> CreateTestServerWithCustomClientAndConversationsAsync(string agentName, string instructions, IChatClient chatClient)
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        builder.Services.AddKeyedSingleton($"chat-client-{agentName}", chatClient);
        builder.AddChatClientAgent(agentName, instructions, chatClientServiceKey: $"chat-client-{agentName}");
        builder.AddOpenAIResponses();
        builder.AddOpenAIConversations();

        this._app = builder.Build();
        AIAgent agent = this._app.Services.GetRequiredKeyedService<AIAgent>(agentName);
        this._app.MapOpenAIResponses(agent);
        this._app.MapOpenAIConversations();

        await this._app.StartAsync();

        TestServer testServer = this._app.Services.GetRequiredService<IServer>() as TestServer
            ?? throw new InvalidOperationException("TestServer not found");

        return testServer.CreateClient();
    }

    private async Task<HttpClient> CreateTestServerWithCustomClientAsync(
        string agentName,
        string instructions,
        IChatClient chatClient,
        OpenAIResponsesMapOptions? mapOptions = null)
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        builder.Services.AddKeyedSingleton($"chat-client-{agentName}", chatClient);
        builder.AddChatClientAgent(agentName, instructions, chatClientServiceKey: $"chat-client-{agentName}");
        builder.AddOpenAIResponses();

        this._app = builder.Build();
        AIAgent agent = this._app.Services.GetRequiredKeyedService<AIAgent>(agentName);
        this._app.MapOpenAIResponses(agent, responsesPath: null, mapOptions);

        await this._app.StartAsync();

        TestServer testServer = this._app.Services.GetRequiredService<IServer>() as TestServer
            ?? throw new InvalidOperationException("TestServer not found");

        return testServer.CreateClient();
    }

    private async Task<HttpClient> CreateTestServerWithHostedToolAsync(
        string agentName,
        IChatClient chatClient,
        AITool tool,
        OpenAIResponsesMapOptions? mapOptions = null)
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        IAgentHostBuilder agentBuilder = builder
            .AddAIAgent(agentName, (_, name) => new ChatClientAgent(chatClient, "You are a helpful assistant.", name, tools: [tool]));
        builder.AddOpenAIResponses();

        this._app = builder.Build();
        this._app.MapOpenAIResponses(agentBuilder, path: null, mapOptions);
        await this._app.StartAsync();

        TestServer testServer = this._app.Services.GetRequiredService<IServer>() as TestServer
            ?? throw new InvalidOperationException("TestServer not found");

        return testServer.CreateClient();
    }

    private static StringContent CreateClientFunctionRequest(string functionName) =>
        new(
            $$"""
            {
              "input": "What's the weather in Valencia?",
              "tools": [
                {
                  "type": "function",
                  "name": "{{functionName}}",
                  "description": "Client-provided function.",
                  "parameters": {
                    "type": "object",
                    "properties": {
                      "location": { "type": "string" }
                    },
                    "required": [ "location" ],
                    "additionalProperties": false
                  },
                  "strict": true
                }
              ]
            }
            """,
            Encoding.UTF8,
            "application/json");

    private async Task<HttpClient> CreateTestServerWithMultipleAgentsAsync(
        params (string Name, string Instructions, string ResponseText)[] agents)
    {
        WebApplicationBuilder builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();

        foreach ((string name, string instructions, string responseText) in agents)
        {
            IChatClient mockChatClient = new TestHelpers.SimpleMockChatClient(responseText);
            builder.Services.AddKeyedSingleton($"chat-client-{name}", mockChatClient);
            builder.AddChatClientAgent(name, instructions, chatClientServiceKey: $"chat-client-{name}");
        }

        builder.AddOpenAIResponses();

        this._app = builder.Build();

        foreach ((string name, string _, string _) in agents)
        {
            AIAgent agent = this._app.Services.GetRequiredKeyedService<AIAgent>(name);
            this._app.MapOpenAIResponses(agent);
        }

        await this._app.StartAsync();

        TestServer testServer = this._app.Services.GetRequiredService<IServer>() as TestServer
            ?? throw new InvalidOperationException("TestServer not found");

        return testServer.CreateClient();
    }
}
