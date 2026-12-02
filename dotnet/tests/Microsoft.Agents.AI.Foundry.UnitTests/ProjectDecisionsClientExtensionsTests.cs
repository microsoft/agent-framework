// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel;
using System.ClientModel.Primitives;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Threading;
using System.Threading.Tasks;
using Azure.AI.Extensions.OpenAI;
using Azure.AI.Projects;
using Azure.Core;
using Microsoft.Extensions.AI;
using OpenAI.Decisions;

#pragma warning disable OPENAI001 // The OpenAI Decisions API is experimental.
#pragma warning disable MEAI001 // The MEAI decision API is experimental.

namespace Microsoft.Agents.AI.Foundry.UnitTests;

/// <summary>
/// Unit tests for <see cref="ProjectDecisionsClientExtensions"/>.
/// </summary>
public sealed class ProjectDecisionsClientExtensionsTests
{
    private static readonly Uri s_projectEndpoint = new("https://test.services.ai.azure.com/api/projects/test");
    private static readonly Uri s_expectedResourceOpenAIEndpoint = new("https://test.services.ai.azure.com/openai/v1");

    [Fact]
    public void DecisionsClient_AsIDecisionClient_WithNullClient_ThrowsArgumentNullException()
    {
        // Act & Assert
        ArgumentNullException exception = Assert.Throws<ArgumentNullException>(() =>
            ((DecisionsClient)null!).AsIDecisionClient());

        Assert.Equal("decisionsClient", exception.ParamName);
    }

    [Fact]
    public void DecisionsClient_WithFoundryProjectEndpoint_NormalizesToResourceOpenAIEndpoint()
    {
        // Arrange
        DecisionsClient projectDecisionsClient = new ProjectOpenAIClient(s_projectEndpoint, new FakeAuthenticationTokenProvider())
            .GetDecisionsClient();

        // Act
        using IDecisionClient client = projectDecisionsClient.AsIDecisionClient("gpt-6-luna");
        DecisionClientMetadata? metadata = client.GetService<DecisionClientMetadata>();
        DecisionsClient? innerClient = client.GetService<DecisionsClient>();

        // Assert
        Assert.NotNull(metadata);
        Assert.Equal("openai", metadata.ProviderName);
        Assert.Equal(s_expectedResourceOpenAIEndpoint, metadata.ProviderUri);
        Assert.Equal("gpt-6-luna", metadata.DefaultModelId);
        Assert.Equal([DecisionKind.Binary, DecisionKind.Choice, DecisionKind.Score], metadata.SupportedKinds);
        Assert.NotNull(innerClient);
        Assert.Equal(s_expectedResourceOpenAIEndpoint, innerClient.Endpoint);
        Assert.Same(projectDecisionsClient.Pipeline, innerClient.Pipeline);
    }

    [Theory]
    [InlineData("https://test.services.ai.azure.com/api/projects/test/openai/v1")]
    [InlineData("https://test.services.ai.azure.com/api/projects/test/openai/v1/")]
    public void DecisionsClient_WithFoundryProjectEndpoint_NormalizesTrailingSlashVariants(string endpoint)
    {
        // Arrange
        DecisionsClient decisionsClient = new(new ApiKeyCredential("test-key"), new DecisionsClientOptions { Endpoint = new Uri(endpoint) });

        // Act
        using IDecisionClient client = decisionsClient.AsIDecisionClient("gpt-6-luna");
        DecisionsClient? innerClient = client.GetService<DecisionsClient>();

        // Assert
        Assert.NotNull(innerClient);
        Assert.Equal(s_expectedResourceOpenAIEndpoint, innerClient.Endpoint);
        Assert.Same(decisionsClient.Pipeline, innerClient.Pipeline);
    }

    [Fact]
    public void DecisionsClient_WithNonProjectEndpoint_PassesOriginalClientThroughUntouched()
    {
        // Arrange
        Uri customEndpoint = new("https://api.example.com/v1");
        DecisionsClient decisionsClient = new(new ApiKeyCredential("test-key"), new DecisionsClientOptions { Endpoint = customEndpoint });

        // Act
        using IDecisionClient client = decisionsClient.AsIDecisionClient("gpt-6-luna");

        // Assert
        Assert.Same(decisionsClient, client.GetService<DecisionsClient>());
        Assert.Equal(customEndpoint, client.GetService<DecisionClientMetadata>()?.ProviderUri);
    }

    [Fact]
    public async Task DecisionsClient_WithFoundryProjectEndpoint_PostsToResourceDecisionsRoutePreservingPipelineAndAuthAsync()
    {
        // Arrange
        const string ResponseJson = """
            {
              "model": "gpt-6-luna",
              "answers": [
                { "type": "predicate", "name": "refund", "probability": 0.92 }
              ],
              "usage": {
                "input_tokens": 25,
                "output_tokens": 1,
                "total_tokens": 26
              }
            }
            """;

        using CapturingHttpHandler handler = new(ResponseJson);
        using HttpClient httpClient = new(handler);
        AIProjectClient projectClient = new(
            s_projectEndpoint,
            new TestTokenCredential("test-foundry-token"),
            new AIProjectClientOptions { Transport = new HttpClientPipelineTransport(httpClient) });

        using IDecisionClient client = projectClient.GetProjectOpenAIClient().GetDecisionsClient().AsIDecisionClient("gpt-6-luna");
        using JsonDocument state = JsonDocument.Parse("""{ "ticket": "I was charged twice." }""");
        DecisionRequest request = new([new BinaryDecisionQuestion("refund", "Is the customer asking for a refund?")])
        {
            State = state.RootElement,
        };

        // Act
        DecisionResponse response = await client.GetDecisionAsync(request);

        // Assert
        Assert.Equal(new Uri("https://test.services.ai.azure.com/openai/v1/decisions"), handler.LastRequestUri);
        Assert.Equal("Bearer test-foundry-token", handler.LastAuthorizationHeader);
        Assert.NotNull(handler.LastRequestBody);
        JsonNode body = JsonNode.Parse(handler.LastRequestBody)!;
        Assert.Equal("gpt-6-luna", (string?)body["model"]);
        Assert.Equal("refund", (string?)body["questions"]![0]!["name"]);
        Assert.Equal("gpt-6-luna", response.ModelId);
        Assert.Equal(26, response.Usage?.TotalTokenCount);
        BinaryDecisionAnswer answer = Assert.IsType<BinaryDecisionAnswer>(Assert.Single(response.Answers));
        Assert.Equal("refund", answer.QuestionId);
        Assert.Equal(0.92, answer.TrueProbability);
    }

    private sealed class CapturingHttpHandler(string responseJson) : HttpMessageHandler
    {
        public Uri? LastRequestUri { get; private set; }

        public string? LastAuthorizationHeader { get; private set; }

        public string? LastRequestBody { get; private set; }

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            this.LastRequestUri = request.RequestUri;
            this.LastAuthorizationHeader = request.Headers.TryGetValues("Authorization", out System.Collections.Generic.IEnumerable<string>? authValues)
                ? string.Join(",", authValues)
                : null;
            this.LastRequestBody = request.Content is not null
#if NET
                ? await request.Content.ReadAsStringAsync(cancellationToken).ConfigureAwait(false)
#else
                ? await request.Content.ReadAsStringAsync().ConfigureAwait(false)
#endif
                : null;

            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(responseJson, Encoding.UTF8, "application/json"),
            };
        }
    }

    private sealed class TestTokenCredential(string token) : TokenCredential
    {
        public override AccessToken GetToken(TokenRequestContext requestContext, CancellationToken cancellationToken) =>
            new(token, DateTimeOffset.UtcNow.AddHours(1));

        public override ValueTask<AccessToken> GetTokenAsync(TokenRequestContext requestContext, CancellationToken cancellationToken) =>
            new(this.GetToken(requestContext, cancellationToken));
    }
}
