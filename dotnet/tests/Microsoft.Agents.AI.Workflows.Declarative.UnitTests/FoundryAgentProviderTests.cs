// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Collections.Generic;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Azure.AI.Projects;
using Azure.Core;
using Microsoft.Extensions.AI;
using Moq;

namespace Microsoft.Agents.AI.Workflows.Declarative.UnitTests;

/// <summary>Exercises the Foundry provider against an in-memory project transport.</summary>
public sealed class FoundryAgentProviderTests
{
    private const string ProjectPath = "/api/projects/test-project";
    private const string ConversationId = "conv_test";
    private const string MessageId = "msg_test";
    private const string AgentName = "test-agent";
    private const string AgentVersion = "2";
    private const string MessageItem = """
        {"type":"message","id":"msg_test","role":"user","status":"completed","content":[{"type":"input_text","text":"Hello"}]}
        """;
    private const string ReplyItem = """
        {"type":"message","id":"msg_reply","role":"assistant","status":"completed","content":[{"type":"output_text","text":"Hello back","annotations":[]}]}
        """;
    private const string AgentVersionResponse = """
        {"object":"agent.version","id":"test-agent:2","name":"test-agent","version":"2",
         "created_at":1761771936,"definition":{"kind":"prompt","model":"test-model","instructions":"Be helpful.","tools":[]}}
        """;
    private const string StreamingResponse = """
        event: response.created
        data: {"type":"response.created","response":{"id":"resp_test","object":"response","created_at":1761771936,"status":"in_progress","model":"test-model","output":[]}}

        event: response.output_text.delta
        data: {"type":"response.output_text.delta","item_id":"msg_reply","output_index":0,"content_index":0,"delta":"Hello back"}

        event: response.completed
        data: {"type":"response.completed","response":{"id":"resp_test","object":"response","created_at":1761771936,"status":"completed","model":"test-model","output":[]}}


        """;

    /// <summary>New conversations and their messages can be created and read back.</summary>
    [Fact]
    public async Task ConversationAndMessageRoundTripAsync()
    {
        // Arrange
        string? submittedItems = null;
        using HttpClient httpClient = CreateHttpClient(async request =>
        {
            string path = request.RequestUri!.AbsolutePath;
            if (request.Method == HttpMethod.Post && path.EndsWith("/conversations", StringComparison.Ordinal))
            {
                return JsonResponse("""{"id":"conv_test","object":"conversation","created_at":1761771936,"metadata":{}}""");
            }

            if (request.Method == HttpMethod.Post && path.EndsWith($"/conversations/{ConversationId}/items", StringComparison.Ordinal))
            {
                submittedItems = await request.Content!.ReadAsStringAsync();
                return JsonResponse($$"""{"object":"list","data":[{{MessageItem}}],"has_more":false}""");
            }

            Assert.Equal(HttpMethod.Get, request.Method);
            Assert.EndsWith($"/conversations/{ConversationId}/items/{MessageId}", path, StringComparison.Ordinal);
            return JsonResponse(MessageItem);
        });
        FoundryAgentProvider provider = CreateProvider(httpClient);
        CancellationToken cancellationToken = TestContext.Current.CancellationToken;

        // Act
        string conversationId = await provider.CreateConversationAsync(cancellationToken);
        ChatMessage created = await provider.CreateMessageAsync(conversationId, new ChatMessage(ChatRole.User, "Hello"), cancellationToken);
        ChatMessage retrieved = await provider.GetMessageAsync(conversationId, MessageId, cancellationToken);

        // Assert
        Assert.Equal(ConversationId, conversationId);
        Assert.NotNull(submittedItems);
        using JsonDocument body = JsonDocument.Parse(submittedItems);
        JsonElement item = Assert.Single(body.RootElement.GetProperty("items").EnumerateArray());
        Assert.Equal("message", item.GetProperty("type").GetString());
        Assert.Equal("Hello", Assert.Single(item.GetProperty("content").EnumerateArray()).GetProperty("text").GetString());
        Assert.Equal(ChatRole.User, created.Role);
        Assert.Equal(ChatRole.User, retrieved.Role);
        Assert.Equal("Hello", created.Text);
        Assert.Equal(created.Text, retrieved.Text);
    }

    /// <summary>Creating one message requires one message in the service response.</summary>
    [Theory]
    [InlineData(0)]
    [InlineData(2)]
    public async Task CreateMessageRejectsUnexpectedMessageCountAsync(int count)
    {
        // Arrange
        string items = count == 0 ? "" : $"{MessageItem},{ReplyItem}";
        using HttpClient httpClient = CreateHttpClient(request =>
        {
            Assert.Equal(HttpMethod.Post, request.Method);
            Assert.EndsWith($"/conversations/{ConversationId}/items", request.RequestUri!.AbsolutePath, StringComparison.Ordinal);
            return Task.FromResult(JsonResponse($$"""{"object":"list","data":[{{items}}],"has_more":false}"""));
        });
        FoundryAgentProvider provider = CreateProvider(httpClient);

        // Act
        var exception = await Assert.ThrowsAsync<InvalidOperationException>(() =>
            provider.CreateMessageAsync(ConversationId, new ChatMessage(ChatRole.User, "Hello"), TestContext.Current.CancellationToken));

        // Assert
        Assert.Contains(ConversationId, exception.Message, StringComparison.Ordinal);
        Assert.EndsWith($"but got {count}.", exception.Message, StringComparison.Ordinal);
    }

    /// <summary>Conversation listing forwards pagination and sort order and converts each returned message.</summary>
    [Theory]
    [InlineData(true, "desc")]
    [InlineData(false, "asc")]
    public async Task GetMessagesForwardsPaginationAndOrderAsync(bool newestFirst, string expectedOrder)
    {
        // Arrange
        string? query = null;
        using HttpClient httpClient = CreateHttpClient(request =>
        {
            Assert.Equal(HttpMethod.Get, request.Method);
            Assert.EndsWith($"/conversations/{ConversationId}/items", request.RequestUri!.AbsolutePath, StringComparison.Ordinal);
            query = request.RequestUri.Query;
            return Task.FromResult(JsonResponse($$"""{"object":"list","data":[{{MessageItem}},{{ReplyItem}}],"has_more":false}"""));
        });
        FoundryAgentProvider provider = CreateProvider(httpClient);
        List<ChatMessage> messages = [];

        // Act
        await foreach (ChatMessage message in provider.GetMessagesAsync(ConversationId, limit: 3, after: "msg_previous", newestFirst: newestFirst, cancellationToken: TestContext.Current.CancellationToken))
        {
            messages.Add(message);
        }

        // Assert
        Assert.NotNull(query);
        string[] parameters = query.TrimStart('?').Split('&');
        Assert.Contains("limit=3", parameters);
        Assert.Contains("after=msg_previous", parameters);
        Assert.Equal($"order={expectedOrder}", Assert.Single(parameters, parameter => parameter.StartsWith("order=", StringComparison.Ordinal)));
        Assert.Collection(messages,
            message =>
            {
                Assert.Equal(ChatRole.User, message.Role);
                Assert.Equal("Hello", message.Text);
            },
            message =>
            {
                Assert.Equal(ChatRole.Assistant, message.Role);
                Assert.Equal("Hello back", message.Text);
            });
    }

    /// <summary>Latest and pinned lookups use different endpoints and each resolved reference is reused.</summary>
    [Theory]
    [InlineData(null)]
    [InlineData(AgentVersion)]
    public async Task InvokeAgentResolvesAndReusesVersionAsync(string? version)
    {
        // Arrange
        int lookups = 0;
        List<string> requests = [];
        using HttpClient httpClient = CreateHttpClient(async request =>
        {
            string path = request.RequestUri!.AbsolutePath;
            if (request.Method == HttpMethod.Get)
            {
                lookups++;
                if (version is null)
                {
                    Assert.EndsWith($"/agents/{AgentName}", path, StringComparison.Ordinal);
                    return JsonResponse($$"""{"object":"agent","id":"test-agent","name":"test-agent","versions":{"latest":{{AgentVersionResponse}}} }""");
                }

                Assert.EndsWith($"/agents/{AgentName}/versions/{AgentVersion}", path, StringComparison.Ordinal);
                return JsonResponse(AgentVersionResponse);
            }

            Assert.Equal(HttpMethod.Post, request.Method);
            Assert.EndsWith("/responses", path, StringComparison.Ordinal);
            requests.Add(await request.Content!.ReadAsStringAsync());
            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(StreamingResponse, Encoding.UTF8, "text/event-stream"),
            };
        });
        FoundryAgentProvider provider = CreateProvider(httpClient);
        CancellationToken cancellationToken = TestContext.Current.CancellationToken;

        // Act
        List<AgentResponseUpdate> initial = await CollectAsync(provider.InvokeAgentAsync(
            AgentName, version, ConversationId, [new ChatMessage(ChatRole.User, "Hello")],
            new Dictionary<string, object?> { ["topic"] = "weather" }, cancellationToken));
        List<AgentResponseUpdate> followUp = await CollectAsync(provider.InvokeAgentAsync(
            AgentName, version, ConversationId, messages: null, inputArguments: null, cancellationToken));

        // Assert
        Assert.Equal(1, lookups);
        Assert.Equal(2, requests.Count);
        using JsonDocument firstRequest = JsonDocument.Parse(requests[0]);
        using JsonDocument secondRequest = JsonDocument.Parse(requests[1]);
        JsonElement first = firstRequest.RootElement;
        Assert.Equal("weather", first.GetProperty("structured_inputs").GetProperty("topic").GetString());
        Assert.Contains("Hello", first.GetProperty("input").GetRawText(), StringComparison.Ordinal);
        Assert.False(secondRequest.RootElement.TryGetProperty("structured_inputs", out _));
        foreach (JsonElement request in new[] { first, secondRequest.RootElement })
        {
            Assert.True(request.TryGetProperty("agent_reference", out JsonElement agent), request.GetRawText());
            Assert.Equal(AgentName, agent.GetProperty("name").GetString());
            Assert.Equal(AgentVersion, agent.GetProperty("version").GetString());
        }

        Assert.Equal("Hello back", string.Concat(initial.Select(update => update.Text)));
        Assert.Equal("Hello back", string.Concat(followUp.Select(update => update.Text)));
        Assert.All(initial.Concat(followUp), update => Assert.Equal(AgentName, update.AuthorName));
    }

    private static HttpClient CreateHttpClient(Func<HttpRequestMessage, Task<HttpResponseMessage>> sendAsync) =>
        new(new ProjectTransport(sendAsync) { CheckCertificateRevocationList = true });

    private static FoundryAgentProvider CreateProvider(HttpClient httpClient)
    {
        var credential = new Mock<TokenCredential>();
        credential.Setup(value => value.GetTokenAsync(It.IsAny<TokenRequestContext>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(new AccessToken("fake-token", DateTimeOffset.UtcNow.AddHours(1)));
        return new FoundryAgentProvider(new Uri($"https://foundry.example{ProjectPath}"), credential.Object)
        {
            AIProjectClientOptions = new AIProjectClientOptions { Transport = new HttpClientPipelineTransport(httpClient) },
        };
    }

    private static HttpResponseMessage JsonResponse(string json) =>
        new(HttpStatusCode.OK) { Content = new StringContent(json, Encoding.UTF8, "application/json") };

    private static async Task<List<AgentResponseUpdate>> CollectAsync(IAsyncEnumerable<AgentResponseUpdate> updates)
    {
        List<AgentResponseUpdate> results = [];
        await foreach (AgentResponseUpdate update in updates)
        {
            results.Add(update);
        }

        return results;
    }

    private sealed class ProjectTransport(Func<HttpRequestMessage, Task<HttpResponseMessage>> sendAsync) : HttpClientHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            cancellationToken.ThrowIfCancellationRequested();
            return sendAsync(request);
        }
    }
}
