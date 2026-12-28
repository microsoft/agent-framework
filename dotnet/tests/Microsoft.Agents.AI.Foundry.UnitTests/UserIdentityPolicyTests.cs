// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Collections.Generic;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Azure.AI.Extensions.OpenAI;
using Azure.AI.Projects;
using Microsoft.Extensions.AI;

#pragma warning disable OPENAI001, MEAI001, MAAI001, SCME0001

namespace Microsoft.Agents.AI.Foundry.UnitTests;

/// <summary>
/// Unit tests for <see cref="UserIdentityPolicy"/>.
/// </summary>
public sealed class UserIdentityPolicyTests
{
    private static readonly Uri s_projectEndpoint = new("https://test.services.ai.azure.com/api/projects/test-project");
    private static readonly Uri s_agentEndpoint = new("https://test.services.ai.azure.com/api/projects/test-project/agents/test-agent/endpoint/protocols/openai");

    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    [InlineData("\t")]
    public async Task ProcessAndProcessAsync_WhitespaceIdentity_ThrowsAsync(string whitespaceIdentity)
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
#pragma warning disable CA5399
        using var http = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        ClientPipeline pipeline = ClientPipeline.Create(
            new ClientPipelineOptions { Transport = new HttpClientPipelineTransport(http) },
            perCallPolicies: default,
            perTryPolicies: default,
            beforeTransportPolicies: default);
        using PipelineMessage syncMessage = CreatePipelineMessage(pipeline);
        using PipelineMessage asyncMessage = CreatePipelineMessage(pipeline);
        UserIdentityScope.Current = whitespaceIdentity;

        try
        {
            // Act
            ArgumentException syncEx = Assert.Throws<ArgumentException>(
                () => UserIdentityPolicy.Instance.Process(
                    syncMessage,
                    [UserIdentityPolicy.Instance, TerminalPolicy.Instance],
                    0));
            ArgumentException asyncEx = await Assert.ThrowsAsync<ArgumentException>(
                async () => await UserIdentityPolicy.Instance.ProcessAsync(
                    asyncMessage,
                    [UserIdentityPolicy.Instance, TerminalPolicy.Instance],
                    0));

            // Assert
            Assert.Equal("userIdentity", syncEx.ParamName);
            Assert.Equal("userIdentity", asyncEx.ParamName);
        }
        finally
        {
            UserIdentityScope.Current = null;
        }
    }

    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    public async Task ProcessAsync_RestoredWhitespaceUserIdentity_RunAndStreaming_ThrowsBeforeTransportAsync(string whitespaceIdentity)
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryAgent agent, HttpClient http) = CreateProjectFoundryAgent(handler);
        using (http)
        {
            ChatClientAgentSession original = await agent.CreateFoundryHostedAgentSessionAsync(userIdentity: "alice");
            JsonElement serialized = await agent.SerializeSessionAsync(original);
            string tamperedJson = serialized.GetRawText().Replace(
                "\"alice\"",
                JsonSerializer.Serialize(whitespaceIdentity, AgentAbstractionsJsonUtilities.DefaultOptions));
            using var doc = JsonDocument.Parse(tamperedJson);
            AgentSession restored = await agent.DeserializeSessionAsync(doc.RootElement);

            // Act
            ArgumentException runEx = await Assert.ThrowsAsync<ArgumentException>(
                () => agent.RunAsync("hi", restored));
            ArgumentException streamEx = await Assert.ThrowsAsync<ArgumentException>(
                async () =>
                {
                    await foreach (AgentResponseUpdate _ in agent.RunStreamingAsync("hi", restored))
                    {
                        // Drain the stream so transport validation executes.
                    }
                });

            // Assert
            Assert.Equal("userIdentity", runEx.ParamName);
            Assert.Equal("userIdentity", streamEx.ParamName);
            Assert.Empty(handler.Requests);
        }
    }

    [Fact]
    public async Task ProcessAsync_UnDelegatedRun_StripsPreExistingUserIdentityHeaderFromClientPoliciesAsync()
    {
        // Arrange
        using var handler = new RecordingHandler(MinimalResponseJson());
        (FoundryAgent agent, HttpClient http) = CreateProjectFoundryAgent(
            handler,
            configureOptions: opts =>
            {
                opts.AddPolicy(new StampUserIdentityPolicy("per-call-injected"), PipelinePosition.PerCall);
                opts.AddPolicy(new StampUserIdentityPolicy("before-transport-injected"), PipelinePosition.BeforeTransport);
            });
        using (http)
        {
            ChatClientAgentSession session = await agent.CreateFoundryHostedAgentSessionAsync();

            // Act
            await agent.RunAsync("hi", session);

            // Assert
            RecordedRequest request = Assert.Single(handler.Requests);
            Assert.False(request.Headers.ContainsKey(FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName));
        }
    }

    [Fact]
    public async Task ProcessAsync_BoundUserIdentity_OverridesClientBeforeTransportPolicyAsync()
    {
        // Arrange
        using var projectHandler = new RecordingHandler(MinimalResponseJson());
        using var endpointHandler = new RecordingHandler(MinimalResponseJson());
        (FoundryAgent projectAgent, HttpClient projectHttp) = CreateProjectFoundryAgent(
            projectHandler,
            configureOptions: opts => opts.AddPolicy(new StampUserIdentityPolicy("spoofed-user"), PipelinePosition.BeforeTransport));
        (FoundryAgent endpointAgent, HttpClient endpointHttp) = CreateAgentEndpointFoundryAgent(
            endpointHandler,
            configureOptions: opts => opts.AddPolicy(new StampUserIdentityPolicy("spoofed-user"), PipelinePosition.BeforeTransport));
        using (projectHttp)
        using (endpointHttp)
        {
            ChatClientAgentSession projectSession = await projectAgent.CreateFoundryHostedAgentSessionAsync(userIdentity: "alice");
            ChatClientAgentSession endpointSession = await endpointAgent.CreateFoundryHostedAgentSessionAsync(userIdentity: "bob");

            // Act
            await projectAgent.RunAsync("hi", projectSession);
            await endpointAgent.RunAsync("hi", endpointSession);

            // Assert
            RecordedRequest projectRequest = Assert.Single(projectHandler.Requests);
            Assert.Equal("alice", projectRequest.Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]);
            RecordedRequest endpointRequest = Assert.Single(endpointHandler.Requests);
            Assert.Equal("bob", endpointRequest.Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]);
        }
    }

    private static (FoundryAgent Agent, HttpClient HttpClient) CreateProjectFoundryAgent(
        RecordingHandler handler,
        Action<AIProjectClientOptions>? configureOptions = null)
    {
#pragma warning disable CA5399
        var http = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        var options = new AIProjectClientOptions
        {
            Transport = new HttpClientPipelineTransport(http),
        };
        configureOptions?.Invoke(options);

        var agent = new FoundryAgent(
            s_projectEndpoint,
            new FakeAuthenticationTokenProvider(),
            model: "gpt-4o-mini",
            instructions: "Test",
            clientOptions: options);

        return (agent, http);
    }

    private static (FoundryAgent Agent, HttpClient HttpClient) CreateAgentEndpointFoundryAgent(
        RecordingHandler handler,
        Action<ProjectOpenAIClientOptions>? configureOptions = null)
    {
#pragma warning disable CA5399
        var http = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        var options = new ProjectOpenAIClientOptions
        {
            Transport = new HttpClientPipelineTransport(http),
        };
        configureOptions?.Invoke(options);

        var agent = new FoundryAgent(
            s_agentEndpoint,
            new FakeAuthenticationTokenProvider(),
            clientOptions: options);

        return (agent, http);
    }

    private static PipelineMessage CreatePipelineMessage(ClientPipeline pipeline)
    {
        PipelineMessage message = pipeline.CreateMessage();
        message.Request.Method = "POST";
        message.Request.Uri = new Uri("https://example.test/");
        return message;
    }

    private static string MinimalResponseJson() => """
        {
          "id":"resp_1","object":"response","created_at":1700000000,"status":"completed",
          "model":"fake","output":[],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}
        }
        """;

    private sealed class StampUserIdentityPolicy(string identity) : PipelinePolicy
    {
        public override void Process(PipelineMessage message, IReadOnlyList<PipelinePolicy> pipeline, int currentIndex)
        {
            message.Request.Headers.Set(UserIdentityPolicy.UserIdentityHeader, identity);
            ProcessNext(message, pipeline, currentIndex);
        }

        public override ValueTask ProcessAsync(PipelineMessage message, IReadOnlyList<PipelinePolicy> pipeline, int currentIndex)
        {
            message.Request.Headers.Set(UserIdentityPolicy.UserIdentityHeader, identity);
            return ProcessNextAsync(message, pipeline, currentIndex);
        }
    }

    private sealed class TerminalPolicy : PipelinePolicy
    {
        public static TerminalPolicy Instance { get; } = new();

        public override void Process(PipelineMessage message, IReadOnlyList<PipelinePolicy> pipeline, int currentIndex)
        {
        }

        public override ValueTask ProcessAsync(PipelineMessage message, IReadOnlyList<PipelinePolicy> pipeline, int currentIndex) =>
            default;
    }

    private sealed class RecordingHandler(string body) : HttpMessageHandler
    {
        public List<RecordedRequest> Requests { get; } = [];

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (var h in request.Headers)
            {
                headers[h.Key] = string.Join(",", h.Value);
            }

#if NET
            string requestBody = request.Content is null
                ? string.Empty
                : await request.Content.ReadAsStringAsync(cancellationToken).ConfigureAwait(false);
#else
            string requestBody = request.Content is null
                ? string.Empty
                : await request.Content.ReadAsStringAsync().ConfigureAwait(false);
#endif

            this.Requests.Add(new RecordedRequest(headers, requestBody));

            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(body, Encoding.UTF8, "application/json"),
                RequestMessage = request,
            };
        }
    }

    private sealed class RecordedRequest(Dictionary<string, string> headers, string body)
    {
        public Dictionary<string, string> Headers { get; } = headers;

        public string Body { get; } = body;
    }
}
