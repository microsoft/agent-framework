// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Net;
using System.Net.Http;
using System.Runtime.CompilerServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Azure.AI.Projects;

#pragma warning disable OPENAI001, MEAI001, MAAI001, SCME0001

namespace Microsoft.Agents.AI.Foundry.UnitTests;

/// <summary>
/// Unit tests for <see cref="HostedSessionIdCapturePolicy"/>.
/// </summary>
public sealed class HostedSessionIdCapturePolicyTests
{
    private static readonly Uri s_projectEndpoint = new("https://test.services.ai.azure.com/api/projects/test-project");

    [Fact]
    public async Task ProcessAsync_ConflictingResponseHeaders_Unpinned_ThrowsAndDoesNotPersistAsync()
    {
        // Arrange
        using var handler = new MultiHeaderRecordingHandler(
            MinimalResponseJson(),
            responseSessionIdHeaders: ["sess-1", "sess-2"]);
        (FoundryAgent agent, HttpClient http) = CreateProjectFoundryAgent(handler);
        using (http)
        {
            ChatClientAgentSession session = await agent.CreateFoundryHostedAgentSessionAsync();

            // Act
            InvalidOperationException ex = await Assert.ThrowsAsync<InvalidOperationException>(
                () => agent.RunAsync("hi", session));

            // Assert
            Assert.Contains("Conflicting", ex.Message, StringComparison.Ordinal);
            Assert.Null(session.FoundryHostedAgentSessionId);
        }
    }

    [Fact]
    public async Task ProcessAsync_ConflictingResponseHeaders_Pinned_ThrowsAndPreservesPinAsync()
    {
        // Arrange
        using var handler = new MultiHeaderRecordingHandler(
            MinimalResponseJson(),
            responseSessionIdHeaders: ["sess-1", "sess-2"]);
        (FoundryAgent agent, HttpClient http) = CreateProjectFoundryAgent(handler);
        using (http)
        {
            ChatClientAgentSession session = await agent.CreateFoundryHostedAgentSessionAsync(hostedSessionId: "sess-1");

            // Act
            InvalidOperationException ex = await Assert.ThrowsAsync<InvalidOperationException>(
                () => agent.RunAsync("hi", session));

            // Assert
            Assert.Contains("Conflicting", ex.Message, StringComparison.Ordinal);
            Assert.Equal("sess-1", session.FoundryHostedAgentSessionId);
        }
    }

    [Fact]
    public async Task ProcessAsync_DuplicateIdenticalResponseHeaders_UnpinnedAndPinned_SucceedsAsync()
    {
        // Arrange
        using var handler = new MultiHeaderRecordingHandler(
            MinimalResponseJson(),
            responseSessionIdHeaders: ["sess-1", "  sess-1  "]);
        (FoundryAgent agent, HttpClient http) = CreateProjectFoundryAgent(handler);
        using (http)
        {
            ChatClientAgentSession unpinnedSession = await agent.CreateFoundryHostedAgentSessionAsync();
            ChatClientAgentSession pinnedSession = await agent.CreateFoundryHostedAgentSessionAsync(hostedSessionId: "sess-1");

            // Act
            await agent.RunAsync("hi", unpinnedSession);
            await agent.RunAsync("hi", pinnedSession);

            // Assert
            Assert.Equal("sess-1", unpinnedSession.FoundryHostedAgentSessionId);
            Assert.Equal("sess-1", pinnedSession.FoundryHostedAgentSessionId);
        }
    }

    [Fact]
    public async Task ProcessAsync_WhitespaceAndMixedResponseHeaders_IgnoresBlankValuesAsync()
    {
        // Arrange
        using var whitespaceOnlyHandler = new MultiHeaderRecordingHandler(
            MinimalResponseJson(),
            responseSessionIdHeaders: ["", "   "]);
        using var mixedHandler = new MultiHeaderRecordingHandler(
            MinimalResponseJson(),
            responseSessionIdHeaders: ["  ", "sess-1", ""]);
        (FoundryAgent whitespaceAgent, HttpClient http1) = CreateProjectFoundryAgent(whitespaceOnlyHandler);
        (FoundryAgent mixedAgent, HttpClient http2) = CreateProjectFoundryAgent(mixedHandler);
        using (http1)
        using (http2)
        {
            ChatClientAgentSession blankSession = await whitespaceAgent.CreateFoundryHostedAgentSessionAsync();
            ChatClientAgentSession mixedSession = await mixedAgent.CreateFoundryHostedAgentSessionAsync();

            // Act
            await whitespaceAgent.RunAsync("hi", blankSession);
            await mixedAgent.RunAsync("hi", mixedSession);

            // Assert
            Assert.Null(blankSession.FoundryHostedAgentSessionId);
            Assert.Equal("sess-1", mixedSession.FoundryHostedAgentSessionId);
        }
    }

    [Fact]
    public void Process_ConflictingAndDuplicateHeaders_BehaveConsistently()
    {
        // Arrange
        using var duplicateHandler = new MultiHeaderRecordingHandler(
            MinimalResponseJson(),
            responseSessionIdHeaders: ["sess-1", "sess-1"]);
        using var conflictingHandler = new MultiHeaderRecordingHandler(
            MinimalResponseJson(),
            responseSessionIdHeaders: ["sess-1", "sess-2"]);
#pragma warning disable CA5399
        using var duplicateHttp = new HttpClient(duplicateHandler, disposeHandler: false);
        using var conflictingHttp = new HttpClient(conflictingHandler, disposeHandler: false);
#pragma warning restore CA5399
        ClientPipeline duplicatePipeline = ClientPipeline.Create(
            new ClientPipelineOptions { Transport = new HttpClientPipelineTransport(duplicateHttp) },
            perCallPolicies: [HostedSessionIdCapturePolicy.Instance],
            perTryPolicies: default,
            beforeTransportPolicies: default);
        ClientPipeline conflictingPipeline = ClientPipeline.Create(
            new ClientPipelineOptions { Transport = new HttpClientPipelineTransport(conflictingHttp) },
            perCallPolicies: [HostedSessionIdCapturePolicy.Instance],
            perTryPolicies: default,
            beforeTransportPolicies: default);

        using PipelineMessage duplicateMessage = CreatePipelineMessage(duplicatePipeline);
        var duplicateBox = new StrongBox<string?>("sess-1");

        using PipelineMessage conflictingMessage = CreatePipelineMessage(conflictingPipeline);
        var conflictingBox = new StrongBox<string?>(null);

        try
        {
            // Act & Assert: duplicate identical headers succeed on pinned box.
            HostedSessionIdCaptureScope.Current = duplicateBox;
            duplicatePipeline.Send(duplicateMessage);
            Assert.Equal("sess-1", duplicateBox.Value);

            // Act & Assert: conflicting headers throw and leave box untouched.
            HostedSessionIdCaptureScope.Current = conflictingBox;
            InvalidOperationException ex = Assert.Throws<InvalidOperationException>(
                () => conflictingPipeline.Send(conflictingMessage));
            Assert.Contains("Conflicting", ex.Message, StringComparison.Ordinal);
            Assert.Null(conflictingBox.Value);
        }
        finally
        {
            HostedSessionIdCaptureScope.Current = null;
        }
    }

    private static (FoundryAgent Agent, HttpClient HttpClient) CreateProjectFoundryAgent(
        MultiHeaderRecordingHandler handler)
    {
#pragma warning disable CA5399
        var http = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        var options = new AIProjectClientOptions
        {
            Transport = new HttpClientPipelineTransport(http),
        };

        var agent = new FoundryAgent(
            s_projectEndpoint,
            new FakeAuthenticationTokenProvider(),
            model: "gpt-4o-mini",
            instructions: "Test",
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

    private sealed class MultiHeaderRecordingHandler : HttpMessageHandler
    {
        private readonly string _body;
        private readonly string[] _responseSessionIdHeaders;

        public MultiHeaderRecordingHandler(string body, string[]? responseSessionIdHeaders = null)
        {
            this._body = body;
            this._responseSessionIdHeaders = responseSessionIdHeaders ?? [];
        }

#if NET
        protected override HttpResponseMessage Send(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            return this.BuildResponse(request);
        }
#endif

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            return Task.FromResult(this.BuildResponse(request));
        }

        private HttpResponseMessage BuildResponse(HttpRequestMessage request)
        {
            var resp = new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(this._body, Encoding.UTF8, "application/json"),
                RequestMessage = request,
            };
            foreach (string value in this._responseSessionIdHeaders)
            {
                resp.Headers.TryAddWithoutValidation(HostedSessionIdCapturePolicy.SessionIdHeader, value);
            }

            return resp;
        }
    }
}
