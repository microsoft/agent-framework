// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel;
using System.ClientModel.Primitives;
using System.Collections.Generic;
using System.Net;
using System.Net.Http;
using System.Runtime.CompilerServices;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Azure.AI.Extensions.OpenAI;
using Azure.AI.Projects;
using Microsoft.Extensions.AI;
using OpenAI;
using OpenAIAgentReference = Azure.AI.Extensions.OpenAI.AgentReference;

#pragma warning disable OPENAI001, MEAI001, MAAI001, SCME0001

namespace Microsoft.Agents.AI.Foundry.UnitTests;

/// <summary>
/// Regression tests for Foundry pipeline policy hardening: multi-value <c>x-agent-session-id</c>
/// response handling, policy registration before caller <c>clientFactory</c> wrapping, and
/// <see cref="UserIdentityPolicy"/> transport-boundary validation, stripping, and pipeline ordering.
/// </summary>
public sealed class FoundryPipelineHardeningTests
{
    private static readonly Uri s_projectEndpoint = new("https://test.services.ai.azure.com/api/projects/test-project");
    private static readonly Uri s_agentEndpoint = new("https://test.services.ai.azure.com/api/projects/test-project/agents/test-agent/endpoint/protocols/openai");

    #region Finding 2: HostedSessionIdCapturePolicy multi-value response headers

    [Fact]
    public async Task HostedSessionIdCapturePolicy_ConflictingResponseHeaders_Unpinned_ThrowsAndDoesNotPersistAsync()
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
    public async Task HostedSessionIdCapturePolicy_ConflictingResponseHeaders_Pinned_ThrowsAndPreservesPinAsync()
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
    public async Task HostedSessionIdCapturePolicy_DuplicateIdenticalResponseHeaders_UnpinnedAndPinned_SucceedsAsync()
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
    public async Task HostedSessionIdCapturePolicy_WhitespaceAndMixedResponseHeaders_IgnoresBlankValuesAsync()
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
    public void HostedSessionIdCapturePolicy_ProcessSync_ConflictingAndDuplicateHeaders_BehaveConsistently()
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

        PipelineMessage duplicateMessage = CreatePipelineMessage(duplicatePipeline);
        var duplicateBox = new StrongBox<string?>("sess-1");

        PipelineMessage conflictingMessage = CreatePipelineMessage(conflictingPipeline);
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

    #endregion

    #region Finding 3: Policy registration before caller clientFactory

    [Fact]
    public async Task FoundryAgent_ProjectEndpoint_NonForwardingClientFactory_AppliesAllRequestPoliciesAsync()
    {
        // Arrange
        using var handler = new MultiHeaderRecordingHandler(
            MinimalResponseJson(),
            responseSessionIdHeaders: ["sess-created"]);
        (FoundryAgent agent, HttpClient http) = CreateProjectFoundryAgent(
            handler,
            clientFactory: inner => new NonForwardingChatClient(inner));
        using (http)
        {
            ChatClientAgentSession session = await agent.CreateFoundryHostedAgentSessionAsync(userIdentity: "alice");
            var runOptions = new ChatClientAgentRunOptions(
                new ChatOptions().WithClientHeader("x-client-end-user-id", "alice-app"));

            // Act
            await agent.RunAsync("hi", session, runOptions);

            // Assert
            RecordedRequest request = Assert.Single(handler.Requests);
            Assert.Equal("alice", request.Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]);
            Assert.Equal("alice-app", request.Headers["x-client-end-user-id"]);
            Assert.Equal("sess-created", session.FoundryHostedAgentSessionId);
        }
    }

    [Fact]
    public async Task FoundryAgent_AgentEndpoint_NonForwardingClientFactory_AppliesAllRequestPoliciesAsync()
    {
        // Arrange
        using var handler = new MultiHeaderRecordingHandler(
            MinimalResponseJson(),
            responseSessionIdHeaders: ["sess-endpoint"]);
        (FoundryAgent agent, HttpClient http) = CreateAgentEndpointFoundryAgent(
            handler,
            clientFactory: inner => new NonForwardingChatClient(inner));
        using (http)
        {
            ChatClientAgentSession session = await agent.CreateFoundryHostedAgentSessionAsync(userIdentity: "alice");
            var runOptions = new ChatClientAgentRunOptions(
                new ChatOptions().WithClientHeader("x-client-end-user-id", "alice-app"));

            // Act
            await agent.RunAsync("hi", session, runOptions);

            // Assert
            RecordedRequest request = Assert.Single(handler.Requests);
            Assert.Equal("alice", request.Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]);
            Assert.Equal("alice-app", request.Headers["x-client-end-user-id"]);
            Assert.Equal("sess-endpoint", session.FoundryHostedAgentSessionId);
        }
    }

    [Fact]
    public async Task AsAIAgent_AgentEndpointAndAgentReference_NonForwardingClientFactory_AppliesAllRequestPoliciesAsync()
    {
        // Arrange
        using var handler = new MultiHeaderRecordingHandler(
            MinimalResponseJson(),
            responseSessionIdHeaders: ["sess-ext"]);
#pragma warning disable CA5399
        using var http = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        var projectClient = new AIProjectClient(
            s_projectEndpoint,
            new FakeAuthenticationTokenProvider(),
            new AIProjectClientOptions { Transport = new HttpClientPipelineTransport(http) });

        IChatClient? capturedEndpointInner = null;
        FoundryAgent endpointAgent = projectClient.AsAIAgent(
            s_agentEndpoint,
            clientFactory: inner =>
            {
                capturedEndpointInner = inner;
                return new NonForwardingChatClient(inner);
            });
        FoundryAgent referenceAgent = projectClient.AsAIAgent(
            new OpenAIAgentReference("test-agent", "1"),
            clientFactory: inner => new NonForwardingChatClient(inner));

        ChatClientAgentSession referenceSession = await referenceAgent.CreateFoundryHostedAgentSessionAsync(userIdentity: "bob");
        var runOptions = new ChatClientAgentRunOptions(
            new ChatOptions().WithClientHeader("x-client-tenant", "tenant-1"));

        // Act
        await referenceAgent.RunAsync("hi", referenceSession, runOptions);

        // Assert: AsAIAgent(Uri agentEndpoint) registered all policies on the inner FoundryChatClient
        // even though the outer NonForwardingChatClient hides OpenAIRequestPolicies from GetService.
        Assert.NotNull(capturedEndpointInner);
        Assert.Null(endpointAgent.GetService<OpenAIRequestPolicies>());
        OpenAIRequestPolicies endpointPolicies = Assert.IsType<OpenAIRequestPolicies>(
            capturedEndpointInner!.GetService<OpenAIRequestPolicies>());
        Assert.True(OpenAIRequestPoliciesTestInspector.ContainsPolicy(endpointPolicies, ClientHeadersPolicy.Instance));
        Assert.True(OpenAIRequestPoliciesTestInspector.ContainsPolicy(endpointPolicies, UserIdentityPolicy.Instance));
        Assert.True(OpenAIRequestPoliciesTestInspector.ContainsPolicy(endpointPolicies, HostedSessionIdCapturePolicy.Instance));

        // Assert: AsAIAgent(OpenAIAgentReference) delivers all three policies end-to-end on the wire.
        RecordedRequest request = Assert.Single(handler.Requests);
        Assert.Equal("bob", request.Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]);
        Assert.Equal("tenant-1", request.Headers["x-client-tenant"]);
        Assert.Equal("sess-ext", referenceSession.FoundryHostedAgentSessionId);
    }

    [Fact]
    public async Task FoundryAgent_ClientFactoryReplacingWithDifferentOpenAIClient_RegistersPoliciesOnReplacementAsync()
    {
        // Arrange
        using var unusedOriginalHandler = new MultiHeaderRecordingHandler(MinimalResponseJson());
        using var replacementHandler = new MultiHeaderRecordingHandler(
            MinimalResponseJson(),
            responseSessionIdHeaders: ["sess-replacement"]);
#pragma warning disable CA5399
        using var replacementHttp = new HttpClient(replacementHandler, disposeHandler: false);
#pragma warning restore CA5399
        IChatClient replacementClient = new OpenAIClient(
                new ApiKeyCredential("fake"),
                new OpenAIClientOptions { Transport = new HttpClientPipelineTransport(replacementHttp) })
            .GetResponsesClient()
            .AsIChatClient("gpt-4o-mini");

        (FoundryAgent agent, HttpClient originalHttp) = CreateProjectFoundryAgent(
            unusedOriginalHandler,
            clientFactory: _ => replacementClient);
        using (originalHttp)
        {
            ChatClientAgentSession session = await agent.CreateFoundryHostedAgentSessionAsync(userIdentity: "alice");
            var runOptions = new ChatClientAgentRunOptions(
                new ChatOptions().WithClientHeader("x-client-end-user-id", "alice-app"));

            // Act
            await agent.RunAsync("hi", session, runOptions);

            // Assert
            Assert.Empty(unusedOriginalHandler.Requests);
            RecordedRequest request = Assert.Single(replacementHandler.Requests);
            Assert.Equal("alice", request.Headers[FoundryChatOptionsExtensions.FoundryHostedAgentUserIdentityHeaderName]);
            Assert.Equal("alice-app", request.Headers["x-client-end-user-id"]);
            Assert.Equal("sess-replacement", session.FoundryHostedAgentSessionId);
        }
    }

    #endregion

    #region Finding 4: UserIdentityPolicy whitespace rejection, header stripping, and BeforeTransport ordering

    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    [InlineData("\t")]
    public async Task UserIdentityPolicy_ProcessAndProcessAsync_WhitespaceIdentity_ThrowsAsync(string whitespaceIdentity)
    {
        // Arrange
        using var handler = new MultiHeaderRecordingHandler(MinimalResponseJson());
#pragma warning disable CA5399
        using var http = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        ClientPipeline pipeline = ClientPipeline.Create(
            new ClientPipelineOptions { Transport = new HttpClientPipelineTransport(http) },
            perCallPolicies: default,
            perTryPolicies: default,
            beforeTransportPolicies: default);
        PipelineMessage syncMessage = CreatePipelineMessage(pipeline);
        PipelineMessage asyncMessage = CreatePipelineMessage(pipeline);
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
    public async Task FoundryAgent_RestoredWhitespaceUserIdentity_RunAndStreaming_ThrowsBeforeTransportAsync(string whitespaceIdentity)
    {
        // Arrange
        using var handler = new MultiHeaderRecordingHandler(MinimalResponseJson());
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
    public async Task FoundryAgent_UnDelegatedRun_StripsPreExistingUserIdentityHeaderFromClientPoliciesAsync()
    {
        // Arrange
        using var handler = new MultiHeaderRecordingHandler(MinimalResponseJson());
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
    public async Task FoundryAgent_BoundUserIdentity_OverridesClientBeforeTransportPolicyAsync()
    {
        // Arrange
        using var projectHandler = new MultiHeaderRecordingHandler(MinimalResponseJson());
        using var endpointHandler = new MultiHeaderRecordingHandler(MinimalResponseJson());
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

    #endregion

    private static (FoundryAgent Agent, HttpClient HttpClient) CreateProjectFoundryAgent(
        MultiHeaderRecordingHandler handler,
        Func<IChatClient, IChatClient>? clientFactory = null,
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
            clientOptions: options,
            clientFactory: clientFactory);

        return (agent, http);
    }

    private static (FoundryAgent Agent, HttpClient HttpClient) CreateAgentEndpointFoundryAgent(
        MultiHeaderRecordingHandler handler,
        Func<IChatClient, IChatClient>? clientFactory = null,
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
            clientOptions: options,
            clientFactory: clientFactory);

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

    private sealed class NonForwardingChatClient(IChatClient inner) : IChatClient
    {
        public Task<ChatResponse> GetResponseAsync(
            IEnumerable<ChatMessage> messages,
            ChatOptions? options = null,
            CancellationToken cancellationToken = default) =>
            inner.GetResponseAsync(messages, options, cancellationToken);

        public IAsyncEnumerable<ChatResponseUpdate> GetStreamingResponseAsync(
            IEnumerable<ChatMessage> messages,
            ChatOptions? options = null,
            CancellationToken cancellationToken = default) =>
            inner.GetStreamingResponseAsync(messages, options, cancellationToken);

        public object? GetService(Type serviceType, object? serviceKey = null) => null;

        public void Dispose() => inner.Dispose();
    }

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

    private sealed class MultiHeaderRecordingHandler : HttpMessageHandler
    {
        private readonly string _body;
        private readonly string[] _responseSessionIdHeaders;

        public MultiHeaderRecordingHandler(string body, string[]? responseSessionIdHeaders = null)
        {
            this._body = body;
            this._responseSessionIdHeaders = responseSessionIdHeaders ?? [];
        }

        public List<RecordedRequest> Requests { get; } = [];

#if NET
        protected override HttpResponseMessage Send(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            string body = string.Empty;
            if (request.Content is not null)
            {
                using System.IO.Stream stream = request.Content.ReadAsStream(cancellationToken);
                using var reader = new System.IO.StreamReader(stream, Encoding.UTF8);
                body = reader.ReadToEnd();
            }

            return this.RecordAndBuildResponse(request, body);
        }
#endif

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
#if NET
            string body = request.Content is null
                ? string.Empty
                : await request.Content.ReadAsStringAsync(cancellationToken).ConfigureAwait(false);
#else
            string body = request.Content is null
                ? string.Empty
                : await request.Content.ReadAsStringAsync().ConfigureAwait(false);
#endif

            return this.RecordAndBuildResponse(request, body);
        }

        private HttpResponseMessage RecordAndBuildResponse(HttpRequestMessage request, string body)
        {
            var headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (var h in request.Headers)
            {
                headers[h.Key] = string.Join(",", h.Value);
            }

            this.Requests.Add(new RecordedRequest(headers, body));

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

    private sealed class RecordedRequest(Dictionary<string, string> headers, string body)
    {
        public Dictionary<string, string> Headers { get; } = headers;

        public string Body { get; } = body;
    }
}
